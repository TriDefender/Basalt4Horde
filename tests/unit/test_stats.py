"""Behaviour tests for ``core/stats``: folding job events into session statistics and the fault guard."""

from __future__ import annotations

from basalt_worker.core.faults import FaultReason
from basalt_worker.core.stats import (
    FAULT_GUARD_MIN_JOBS,
    FAULT_RATE_THRESHOLD,
    FAULT_WINDOW,
    JOB_HISTORY,
    SessionStats,
    should_alert_faults,
)
from basalt_worker.engine.events import JobEvent
from basalt_worker.engine.jobs_types import Outcome


def make_event(
    kind: str,
    *,
    job_id: str = "j1",
    job_kind: str = "prompt",
    kudos: float | None = None,
    outcome: Outcome | None = None,
) -> JobEvent:
    """Build a JobEvent with only the fields the statistics read."""
    return JobEvent(kind=kind, job_id=job_id, job_kind=job_kind, kudos=kudos, outcome=outcome)


def fold_many(stats: SessionStats, kind: str, count: int, *, start_id: int = 0) -> None:
    """Fold ``count`` events of one kind with ids ``j<N>`` so history ordering can be asserted."""
    for offset in range(count):
        stats.fold(make_event(kind, job_id=f"j{start_id + offset}"), now=float(offset))


def test_start_initialises_empty_session() -> None:
    stats = SessionStats.start(now=100.0)
    assert stats.started_at == 100.0
    assert stats.records == []
    assert stats.kudos_total == 0.0
    assert stats.jobs_done() == 0


def test_fold_submitted_makes_record_and_counts_job() -> None:
    stats = SessionStats.start(now=0.0)
    record = stats.fold(make_event("submitted", job_id="j7", job_kind="chat"), now=5.0)
    assert record is not None
    assert (record.job_id, record.kind, record.state, record.ts) == ("j7", "chat", "submitted", 5.0)
    assert record.fault_reason is None
    assert record.kudos is None
    assert record.duration_s == 0.0
    assert stats.jobs_submitted == 1
    assert stats.jobs_done() == 1


def test_fold_faulted_uses_outcome_fields() -> None:
    stats = SessionStats.start(now=0.0)
    outcome = Outcome(state="faulted", fault_reason=FaultReason.GENERATION_ERROR, reward=2.5, duration_s=3.25)
    record = stats.fold(make_event("faulted", job_id="j1", outcome=outcome), now=9.0)
    assert record is not None
    assert record.state == "faulted"
    assert record.fault_reason == "generation_error"
    assert record.kudos == 2.5
    assert record.duration_s == 3.25
    assert stats.jobs_faulted == 1
    assert stats.kudos_total == 2.5


def test_fold_cancelled_and_abandoned_are_counted_separately() -> None:
    stats = SessionStats.start(now=0.0)
    stats.fold(make_event("cancelled", job_id="j1"), now=1.0)
    stats.fold(make_event("abandoned", job_id="j2"), now=2.0)
    stats.fold(make_event("abandoned", job_id="j3"), now=3.0)
    assert stats.jobs_cancelled == 1
    assert stats.jobs_abandoned == 2
    assert stats.jobs_done() == 3


def test_fold_ignores_non_terminal_kinds() -> None:
    stats = SessionStats.start(now=0.0)
    for kind in ("popped", "started", "progress", "skipped"):
        assert stats.fold(make_event(kind, job_id="j1", kudos=5.0), now=1.0) is None
    assert stats.records == []
    assert stats.jobs_done() == 0
    assert stats.kudos_total == 0.0


def test_fold_takes_outcome_reward_over_event_kudos() -> None:
    stats = SessionStats.start(now=0.0)
    outcome = Outcome(state="submitted", reward=7.0)
    stats.fold(make_event("submitted", kudos=99.0, outcome=outcome), now=1.0)
    assert stats.kudos_total == 7.0


def test_fold_falls_back_to_event_kudos_when_outcome_has_no_reward() -> None:
    stats = SessionStats.start(now=0.0)
    stats.fold(make_event("submitted", kudos=4.5, outcome=Outcome(state="submitted")), now=1.0)
    stats.fold(make_event("cancelled", kudos=1.5), now=2.0)
    assert stats.kudos_total == 6.0


def test_fold_keeps_only_numeric_kudos() -> None:
    stats = SessionStats.start(now=0.0)
    none_record = stats.fold(make_event("submitted"), now=1.0)
    string_record = stats.fold(make_event("submitted", kudos="12"), now=2.0)  # type: ignore[arg-type]
    bool_record = stats.fold(make_event("submitted", kudos=True), now=3.0)  # type: ignore[arg-type]
    assert none_record is not None and none_record.kudos is None
    assert string_record is not None and string_record.kudos is None
    assert bool_record is not None and bool_record.kudos is None
    assert stats.kudos_total == 0.0
    assert stats.jobs_submitted == 3  # non-numeric kudos still finishes the job


def test_records_bounded_to_job_history_dropping_oldest() -> None:
    stats = SessionStats.start(now=0.0)
    fold_many(stats, "submitted", JOB_HISTORY + 5)
    assert len(stats.records) == JOB_HISTORY
    assert stats.records[0].job_id == "j5"
    assert stats.records[-1].job_id == f"j{JOB_HISTORY + 4}"
    assert stats.jobs_submitted == JOB_HISTORY + 5  # counters are unaffected by the bound


def test_fault_rate_over_all_records_and_with_window() -> None:
    stats = SessionStats.start(now=0.0)
    assert stats.fault_rate() == 0.0
    fold_many(stats, "faulted", 5)
    fold_many(stats, "submitted", 5, start_id=5)
    assert stats.fault_rate() == 0.5
    assert stats.fault_rate(window=5) == 0.0  # last 5 are all submitted
    assert stats.fault_rate(window=3) == 0.0


def test_fault_rate_with_few_mixed_records() -> None:
    stats = SessionStats.start(now=0.0)
    fold_many(stats, "submitted", 3)
    fold_many(stats, "faulted", 1, start_id=3)
    assert stats.fault_rate(window=FAULT_WINDOW) == 0.25


def test_kudos_per_job_and_zero_jobs_guard() -> None:
    stats = SessionStats.start(now=0.0)
    assert stats.kudos_per_job() == 0.0
    outcome = Outcome(state="submitted", reward=2.5)
    for offset in range(4):
        stats.fold(make_event("submitted", job_id=f"j{offset}", outcome=outcome), now=float(offset))
    assert stats.kudos_total == 10.0
    assert stats.kudos_per_job() == 2.5


def test_kudos_per_hour_and_zero_uptime_guard() -> None:
    stats = SessionStats.start(now=0.0)
    outcome = Outcome(state="submitted", reward=60.0)
    for offset in range(2):
        stats.fold(make_event("submitted", job_id=f"j{offset}", outcome=outcome), now=float(offset))
    assert stats.kudos_per_hour(now=3600.0) == 120.0
    assert stats.kudos_per_hour(now=0.0) == 0.0  # zero uptime guarded
    assert stats.uptime_s(now=0.0) == 0.0
    assert stats.kudos_per_hour(now=-1.0) == 0.0  # clock before session start clamps to zero uptime


def test_kudos_per_minute_bucket_edges_put_boundary_records_in_older_bucket() -> None:
    stats = SessionStats.start(now=0.0)
    # window: minutes=3 ending at now=180 -> (0, 60], (60, 120], (120, 180]
    stats.fold(make_event("submitted", job_id="a", kudos=1.0), now=10.0)  # inside first bucket
    stats.fold(make_event("submitted", job_id="b", kudos=1.0), now=60.0)  # boundary -> older bucket
    stats.fold(make_event("submitted", job_id="c", kudos=1.0), now=60.0001)  # just past boundary
    stats.fold(make_event("submitted", job_id="d", kudos=1.0), now=120.0)  # boundary -> older bucket
    stats.fold(make_event("submitted", job_id="e", kudos=1.0), now=120.0001)  # just past boundary
    stats.fold(make_event("submitted", job_id="f", kudos=1.0), now=180.0)  # now itself -> newest bucket
    stats.fold(make_event("submitted", job_id="g", kudos=1.0), now=0.0)  # exclusive lower edge -> dropped
    buckets = stats.kudos_per_minute(now=180.0, minutes=3)
    assert buckets == [2.0, 2.0, 2.0]
    assert len(buckets) == 3


def test_kudos_per_minute_aggregates_kudos_not_records() -> None:
    stats = SessionStats.start(now=0.0)
    stats.fold(make_event("submitted", job_id="a", kudos=2.0), now=10.0)
    stats.fold(make_event("submitted", job_id="b", kudos=3.0), now=70.0)
    assert stats.kudos_per_minute(now=180.0, minutes=3) == [2.0, 3.0, 0.0]


def test_kudos_per_minute_ignores_records_without_kudos_and_outside_window() -> None:
    stats = SessionStats.start(now=0.0)
    stats.fold(make_event("submitted", job_id="a", kudos=1.0), now=10.0)
    stats.fold(make_event("submitted", job_id="b"), now=20.0)  # no kudos: never counted
    stats.fold(make_event("submitted", job_id="c", kudos=1.0), now=-500.0)  # folded long before the window
    buckets = stats.kudos_per_minute(now=180.0, minutes=3)
    assert buckets == [1.0, 0.0, 0.0]


def test_kudos_per_minute_default_window_is_sixty() -> None:
    stats = SessionStats.start(now=0.0)
    buckets = stats.kudos_per_minute(now=100.0)
    assert len(buckets) == 60
    assert buckets == [0.0] * 60


def test_kudos_per_minute_sum_equals_kudos_bearing_records_inside_window() -> None:
    stats = SessionStats.start(now=0.0)
    outcome = Outcome(state="submitted", reward=1.0)
    for offset in range(6):
        stats.fold(make_event("submitted", job_id=f"j{offset}", outcome=outcome), now=float(offset) + 1.0)
    buckets = stats.kudos_per_minute(now=180.0, minutes=3)
    assert sum(buckets) == 6.0


def test_to_snapshot_exposes_exactly_the_ui_keys() -> None:
    stats = SessionStats.start(now=0.0)
    stats.fold(make_event("submitted", job_id="j1", kudos=5.0), now=10.0)
    stats.fold(make_event("faulted", job_id="j2"), now=20.0)
    snapshot = stats.to_snapshot(now=40.0)
    assert set(snapshot) == {
        "kudos_total",
        "jobs_submitted",
        "jobs_faulted",
        "jobs_cancelled",
        "jobs_abandoned",
        "kudos_per_job",
        "kudos_per_hour",
        "uptime_s",
        "fault_rate",
        "kudos_per_minute",
    }
    assert snapshot["kudos_total"] == 5.0
    assert snapshot["jobs_submitted"] == 1
    assert snapshot["jobs_faulted"] == 1
    assert snapshot["jobs_cancelled"] == 0
    assert snapshot["jobs_abandoned"] == 0
    assert snapshot["kudos_per_job"] == 2.5
    assert snapshot["uptime_s"] == 40.0
    assert snapshot["fault_rate"] == 0.5
    assert snapshot["kudos_per_minute"] == stats.kudos_per_minute(40.0)


def test_should_alert_below_min_jobs_is_false_even_with_high_rate() -> None:
    stats = SessionStats.start(now=0.0)
    fold_many(stats, "faulted", 2)
    fired = should_alert_faults(stats, window=4, threshold=FAULT_RATE_THRESHOLD, min_jobs=3)
    assert fired is False


def test_should_alert_above_threshold_is_true() -> None:
    stats = SessionStats.start(now=0.0)
    fold_many(stats, "faulted", 3)
    fold_many(stats, "submitted", 1, start_id=3)
    fired = should_alert_faults(stats, window=4, threshold=0.5, min_jobs=3)
    assert fired is True


def test_should_alert_exactly_at_threshold_is_false() -> None:
    stats = SessionStats.start(now=0.0)
    fold_many(stats, "faulted", 2)
    fold_many(stats, "submitted", 2, start_id=2)
    fired = should_alert_faults(stats, window=4, threshold=0.5, min_jobs=3)
    assert fired is False


def test_should_alert_below_threshold_is_false() -> None:
    stats = SessionStats.start(now=0.0)
    fold_many(stats, "faulted", 1)
    fold_many(stats, "submitted", 3, start_id=1)
    fired = should_alert_faults(stats, window=4, threshold=0.5, min_jobs=3)
    assert fired is False


def test_should_alert_defaults_match_plan_fault_guard() -> None:
    assert (FAULT_WINDOW, FAULT_RATE_THRESHOLD, FAULT_GUARD_MIN_JOBS) == (20, 0.5, 10)
    quiet = SessionStats.start(now=0.0)
    fold_many(quiet, "faulted", 4)
    fold_many(quiet, "submitted", 16, start_id=4)
    assert should_alert_faults(quiet) is False  # 4/20 = 0.2

    loud = SessionStats.start(now=0.0)
    fold_many(loud, "faulted", 11)
    fold_many(loud, "submitted", 9, start_id=11)
    assert should_alert_faults(loud) is True  # 11/20 = 0.55 > 0.5 with 20 >= min_jobs
