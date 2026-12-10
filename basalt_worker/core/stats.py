"""Session statistics folded from job events (plan §3.5): kudos, per-outcome counters, fault rate, kudos-per-minute series.

Pure domain logic with no clock of its own: every method that depends on time takes the current ``time.monotonic()``
value explicitly, so behaviour is deterministic and directly testable. The TUI reads :meth:`SessionStats.to_snapshot`
and the fault guard (plan §3.5: > 50 % faults over the last 20 jobs) is :func:`should_alert_faults`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from basalt_worker.engine.events import JobEvent

FAULT_WINDOW = 20
FAULT_RATE_THRESHOLD = 0.5
FAULT_GUARD_MIN_JOBS = 10
JOB_HISTORY = 500

_TERMINAL_KINDS = frozenset({"submitted", "faulted", "cancelled", "abandoned"})


@dataclass(frozen=True)
class JobRecord:
    """One finished job, kept for history windows (fault rate, kudos series)."""

    job_id: str
    kind: str  # chat | prompt
    state: str  # submitted | faulted | cancelled | abandoned
    fault_reason: str | None
    kudos: float | None
    duration_s: float
    ts: float  # monotonic time the job finished


@dataclass
class SessionStats:
    """Accumulated statistics for one worker session, folded from terminal job events.

    Records are kept newest-last and bounded to ``JOB_HISTORY`` so the memory footprint stays flat over long sessions.
    """

    started_at: float
    records: list[JobRecord] = field(default_factory=list)
    kudos_total: float = 0.0
    rewarded_jobs: int = 0
    jobs_submitted: int = 0
    jobs_faulted: int = 0
    jobs_cancelled: int = 0
    jobs_abandoned: int = 0

    @classmethod
    def start(cls, now: float) -> SessionStats:
        """Create an empty session starting at the monotonic time ``now``."""
        return cls(started_at=now)

    def fold(self, event: JobEvent, now: float) -> JobRecord | None:
        """Fold one job event into the statistics and return its record.

        Only events whose kind is a terminal state (``submitted`` | ``faulted`` | ``cancelled`` | ``abandoned``) become
        a record; every other kind returns ``None`` and changes nothing. ``event.outcome`` supplies fault reason,
        reward and duration when present, with ``event.kudos`` as the kudos fallback; only numeric kudos are folded
        into ``kudos_total`` and stored.
        """
        if event.kind not in _TERMINAL_KINDS:
            return None
        outcome = event.outcome
        reason = str(outcome.fault_reason) if outcome is not None and outcome.fault_reason is not None else None
        kudos = outcome.reward if outcome is not None else None
        duration = outcome.duration_s if outcome is not None else 0.0
        if kudos is None:
            kudos = event.kudos
        if isinstance(kudos, bool) or not isinstance(kudos, int | float):
            kudos = None
        reward = float(kudos) if kudos is not None else None
        record = JobRecord(
            job_id=event.job_id,
            kind=event.job_kind,
            state=event.kind,
            fault_reason=reason,
            kudos=reward,
            duration_s=duration,
            ts=now,
        )
        self.records.append(record)
        if len(self.records) > JOB_HISTORY:
            del self.records[0]
        if reward is not None:
            self.kudos_total += reward
            self.rewarded_jobs += 1
        if record.state == "submitted":
            self.jobs_submitted += 1
        elif record.state == "faulted":
            self.jobs_faulted += 1
        elif record.state == "cancelled":
            self.jobs_cancelled += 1
        else:
            self.jobs_abandoned += 1
        return record

    def jobs_done(self) -> int:
        """Total finished jobs across all terminal states."""
        return self.jobs_submitted + self.jobs_faulted + self.jobs_cancelled + self.jobs_abandoned

    def fault_rate(self, window: int = FAULT_WINDOW) -> float:
        """Fraction of faulted jobs among the last ``window`` records (0.0 when there are none)."""
        recent = self._last(window)
        if not recent:
            return 0.0
        faulted = sum(1 for record in recent if record.state == "faulted")
        return faulted / len(recent)

    def kudos_per_job(self) -> float:
        """Average per numeric reward reported, including zero-reward submissions."""
        return self.kudos_total / self.rewarded_jobs if self.rewarded_jobs else 0.0

    def kudos_per_hour(self, now: float) -> float:
        """Folded kudos extrapolated to one hour of uptime (0.0 when uptime is not positive)."""
        return self.kudos_total * 3600.0 / max(1.0, self.uptime_s(now))

    def uptime_s(self, now: float) -> float:
        """Seconds since the session started, clamped at 0.0."""
        return max(0.0, now - self.started_at)

    def kudos_per_minute(self, now: float, minutes: int = 60) -> list[float]:
        """Kudos per one-minute bucket, oldest to newest, for the last ``minutes`` minutes.

        Bucket ``i`` covers the half-open interval ``(now - (minutes - i) * 60, now - (minutes - i - 1) * 60]``: a
        record exactly on a boundary belongs to the older bucket, and records outside the window are not counted.
        """
        buckets = [0.0] * minutes
        for record in self.records:
            if record.kudos is None:
                continue
            index = minutes - 1 - int((now - record.ts) // 60)
            if 0 <= index < minutes:
                buckets[index] += record.kudos
        return buckets

    def to_snapshot(self, now: float) -> dict[str, Any]:
        """A plain dict of the aggregates the UI needs, computed at monotonic time ``now``."""
        return {
            "kudos_total": self.kudos_total,
            "jobs_submitted": self.jobs_submitted,
            "jobs_faulted": self.jobs_faulted,
            "jobs_cancelled": self.jobs_cancelled,
            "jobs_abandoned": self.jobs_abandoned,
            "kudos_per_job": self.kudos_per_job(),
            "kudos_per_hour": self.kudos_per_hour(now),
            "uptime_s": self.uptime_s(now),
            "fault_rate": self.fault_rate(),
            "kudos_per_minute": self.kudos_per_minute(now),
        }

    def _last(self, window: int) -> list[JobRecord]:
        """The last ``window`` records, or none when ``window`` is not positive."""
        return self.records[-window:] if window > 0 else []


def should_alert_faults(
    stats: SessionStats,
    *,
    window: int = FAULT_WINDOW,
    threshold: float = FAULT_RATE_THRESHOLD,
    min_jobs: int = FAULT_GUARD_MIN_JOBS,
) -> bool:
    """Decide whether the fault guard should fire (plan §3.5).

    True only when at least ``min_jobs`` of the last ``window`` records are finished jobs AND the fault rate among
    them is strictly greater than ``threshold`` — exactly at the threshold is quiet.
    """
    recent = [record for record in stats._last(window) if record.state in _TERMINAL_KINDS]
    if len(recent) < min_jobs:
        return False
    faulted = sum(1 for record in recent if record.state == "faulted")
    return faulted / len(recent) > threshold
