"""Behaviour tests for ``tui/store``: reducing runtime events into interface state.

Plain synchronous ``apply`` calls — no asyncio, no Textual. The Textual-free import proof runs
in a fresh interpreter because pytest may have imported Textual (via another test module) before
this one; a ``sys.modules`` assertion inside this process would see that and lie.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from basalt_worker.config.settings import EngineSettings, Settings, UiSettings, WorkerSettings
from basalt_worker.core.faults import FaultReason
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
from basalt_worker.tui import store
from basalt_worker.tui.store import (
    ALERT_HISTORY,
    ENGINE_LINE_PREFIX,
    ENGINE_LOG_TAIL,
    JOB_HISTORY,
    LOG_HISTORY,
    Store,
)

OTHER_KINDS = ("worker", "account", "performance", "modes", "news", "messages")


# --- the Textual-free proof ---------------------------------------------------


def test_store_imports_without_textual() -> None:
    """``tui/store.py`` must be importable without Textual being loaded; proved in a fresh interpreter."""
    code = (
        "import sys; import basalt_worker.tui.store; "
        "sys.exit(1 if any(m == 'textual' or m.startswith('textual.') for m in sys.modules) else 0)"
    )
    root = Path(store.__file__).resolve().parents[2]  # the project root: no path of this machine is written down
    result = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


# --- construction ----------------------------------------------------------------


def test_new_store_starts_empty_and_can_install_settings_silently() -> None:
    assert Store().state.last_refresh == 0.0
    assert Store().version == 0
    settings = Settings(engine=EngineSettings(mode="managed"), ui=UiSettings(show_prompts=True))
    fresh = Store(settings=settings, now=123.5)
    assert fresh.state.last_refresh == 123.5
    assert fresh.version == 0  # installing settings at construction is not a change
    assert fresh.state.settings is settings
    assert fresh.state.engine_managed is True
    assert fresh.state.privacy_show_prompts is True
    assert fresh.state.worker_state == "unconfigured"


def test_state_and_version_are_exposed() -> None:
    store_a = Store()
    assert isinstance(store_a.state, store.UiState)
    assert store_a.version == 0
    store_a.apply(WorkerEvent(state="online"))
    assert store_a.version == 1


# --- WorkerEvent -------------------------------------------------------------------


def test_worker_event_sets_state_and_error_detail() -> None:
    worker_store = Store()
    assert worker_store.apply(WorkerEvent(state="online", detail="")) is True
    assert (worker_store.state.worker_state, worker_store.state.worker_error) == ("online", "")
    assert worker_store.apply(WorkerEvent(state="maintenance", detail="stopped by operator")) is True
    assert (worker_store.state.worker_state, worker_store.state.worker_error) == ("maintenance", "stopped by operator")


def test_identical_worker_event_changes_nothing_and_does_not_bump_version() -> None:
    worker_store = Store()
    assert worker_store.apply(WorkerEvent(state="online", detail="fine")) is True
    version = worker_store.version
    assert worker_store.apply(WorkerEvent(state="online", detail="fine")) is False
    assert worker_store.version == version


# --- EngineEvent ---------------------------------------------------------------------


def test_engine_event_sets_state_and_deep_copies_the_facts() -> None:
    engine_store = Store()
    facts = EngineFacts(model_id="original", loaded=True)
    assert engine_store.apply(EngineEvent(state="ready", facts=facts)) is True
    assert engine_store.state.engine_state == "ready"
    assert engine_store.state.engine.model_id == "original"
    facts.model_id = "mutated-after-apply"  # the store keeps its own copy
    assert engine_store.state.engine.model_id == "original"


def test_engine_event_without_facts_keeps_the_previous_facts() -> None:
    engine_store = Store()
    engine_store.apply(EngineEvent(state="ready", facts=EngineFacts(model_id="m")))
    assert engine_store.apply(EngineEvent(state="loading")) is True
    assert engine_store.state.engine_state == "loading"
    assert engine_store.state.engine.model_id == "m"


def test_engine_event_that_repeats_the_state_changes_nothing() -> None:
    engine_store = Store()
    engine_store.apply(EngineEvent(state="down"))
    version = engine_store.version
    assert engine_store.apply(EngineEvent(state="down")) is False
    assert engine_store.version == version


# --- CardEvent ------------------------------------------------------------------------


def test_card_event_stores_card_preview_readiness_and_reason() -> None:
    card_store = Store()
    card = ModelCard(fields={})
    pop_body = {"models": ["qwen"]}
    assert card_store.apply(CardEvent(card=card, pop_body=pop_body, ready=True, reason="")) is True
    assert card_store.state.card is card
    assert card_store.state.card_preview == {"models": ["qwen"]}
    assert card_store.state.card_ready is True
    assert card_store.state.card_reason == ""
    pop_body["models"] = ["mutated-after-apply"]  # the preview is its own dict
    assert card_store.state.card_preview == {"models": ["qwen"]}


def test_card_event_with_no_ready_and_a_reason_is_stored() -> None:
    card_store = Store()
    card_store.apply(CardEvent(card=None, pop_body={}, ready=False, reason="engine is down"))
    assert card_store.state.card is None
    assert card_store.state.card_preview == {}
    assert card_store.state.card_ready is False
    assert card_store.state.card_reason == "engine is down"


# --- StatsEvent ------------------------------------------------------------------------


def test_stats_event_copies_the_snapshot_mapping_into_the_session() -> None:
    stats_store = Store()
    snapshot = {"kudos_total": 5.0, "jobs_submitted": 2}
    assert stats_store.apply(StatsEvent(snapshot=snapshot)) is True
    assert stats_store.state.session == {"kudos_total": 5.0, "jobs_submitted": 2}
    snapshot["kudos_total"] = 99.0  # the session is its own dict
    assert stats_store.state.session["kudos_total"] == 5.0


def test_stats_event_with_a_non_mapping_changes_nothing() -> None:
    stats_store = Store()
    stats_store.apply(StatsEvent(snapshot={"kudos_total": 1.0}))
    version = stats_store.version
    assert stats_store.apply(StatsEvent(snapshot=None)) is False
    assert stats_store.apply(StatsEvent(snapshot="not a mapping")) is False
    assert stats_store.state.session == {"kudos_total": 1.0}
    assert stats_store.version == version


# --- JobEvent: rows ---------------------------------------------------------------------


def test_started_event_creates_a_running_row_with_metadata() -> None:
    job_store = Store()
    assert (
        job_store.apply(JobEvent(kind="started", job_id="j1", job_kind="chat", model="qwen", detail="popped"), now=10.0)
        is True
    )
    row = job_store.job("j1")
    assert row is not None
    assert (row.job_id, row.kind, row.model) == ("j1", "chat", "qwen")
    assert row.state == "running"
    assert row.started_at == 10.0
    assert row.detail == "popped"


def test_started_without_now_uses_the_monotonic_clock() -> None:
    job_store = Store()
    job_store.apply(JobEvent(kind="started", job_id="j1"))
    row = job_store.job("j1")
    assert row is not None
    assert 0.0 < row.started_at <= time.monotonic()


def test_progress_event_updates_only_the_detail() -> None:
    job_store = Store()
    job_store.apply(JobEvent(kind="started", job_id="j1", job_kind="prompt", model="qwen", detail="popped"), now=1.0)
    version = job_store.version
    assert job_store.apply(JobEvent(kind="progress", job_id="j1", detail="generating tokens"), now=2.0) is True
    row = job_store.job("j1")
    assert row is not None
    assert row.detail == "generating tokens"
    assert (row.state, row.kind, row.model, row.started_at) == ("running", "prompt", "qwen", 1.0)
    assert job_store.version == version + 1
    assert job_store.apply(JobEvent(kind="progress", job_id="j1", detail="generating tokens")) is False  # same detail


@pytest.mark.parametrize("kind", ["submitted", "faulted", "cancelled", "abandoned"])
def test_terminal_kinds_finish_the_row(kind: str) -> None:
    job_store = Store()
    job_store.apply(JobEvent(kind="started", job_id="j1", job_kind="chat", model="qwen"), now=1.0)
    outcome = Outcome(state=kind)  # type: ignore[arg-type]
    assert job_store.apply(JobEvent(kind=kind, job_id="j1", detail="done", outcome=outcome), now=9.0) is True
    row = job_store.job("j1")
    assert row is not None
    assert row.state == kind
    assert row.detail == "done"
    assert row.outcome is outcome
    assert row.reward is None and row.fault_reason is None
    assert row.duration_s == 0.0  # taken from the outcome, whose default duration is 0.0


def test_a_full_job_life_lives_in_one_row_with_reward_duration_and_outcome() -> None:
    job_store = Store()
    job_store.apply(JobEvent(kind="started", job_id="j1", job_kind="chat", model="qwen", detail="popped"), now=100.0)
    outcome = Outcome(state="submitted", reward=2.5, duration_s=3.25, progress_posts=2)
    assert job_store.apply(JobEvent(kind="submitted", job_id="j1", detail="ok", kudos=4.0, outcome=outcome), now=105.0)
    rows = list(job_store.state.jobs)
    assert len(rows) == 1  # started → submitted is one row, not two
    row = rows[0]
    assert row.state == "submitted"
    assert row.started_at == 100.0
    assert row.duration_s == 3.25
    assert row.outcome is outcome
    assert row.reward == 4.0  # the event's kudos wins over the outcome's reward
    assert job_store.job("j1") is row


def test_faulted_row_takes_the_fault_reason_value_from_the_outcome() -> None:
    job_store = Store()
    outcome = Outcome(state="faulted", fault_reason=FaultReason.PROMPT_OVERFLOW, duration_s=1.5)
    job_store.apply(JobEvent(kind="faulted", job_id="j1", outcome=outcome), now=5.0)
    row = job_store.job("j1")
    assert row is not None
    assert row.state == "faulted"
    assert row.fault_reason == "prompt_overflow"  # the enum's .value, not the enum itself
    assert row.reward is None
    assert row.duration_s == 1.5


def test_terminal_event_without_an_outcome_keeps_row_fields_none() -> None:
    job_store = Store()
    job_store.apply(JobEvent(kind="cancelled", job_id="j1", detail="cancelled by the client"), now=2.0)
    row = job_store.job("j1")
    assert row is not None
    assert (row.state, row.detail) == ("cancelled", "cancelled by the client")
    assert (row.reward, row.fault_reason, row.duration_s, row.outcome) == (None, None, None, None)


def test_unknown_job_kind_changes_nothing_and_creates_no_row() -> None:
    job_store = Store()
    version = job_store.version
    assert job_store.apply(JobEvent(kind="popped", job_id="jX")) is False
    assert job_store.apply(JobEvent(kind="", job_id="jY")) is False
    assert list(job_store.state.jobs) == []
    assert job_store.job("jX") is None
    assert job_store.version == version


def test_rows_are_newest_last_and_updates_keep_the_position() -> None:
    job_store = Store()
    for job_id in ("j1", "j2", "j3"):
        job_store.apply(JobEvent(kind="started", job_id=job_id), now=1.0)
    assert [row.job_id for row in job_store.state.jobs] == ["j1", "j2", "j3"]
    job_store.apply(JobEvent(kind="progress", job_id="j1", detail="…"), now=2.0)
    assert [row.job_id for row in job_store.state.jobs] == ["j1", "j2", "j3"]  # order unchanged
    assert job_store.job("j2") is not None
    assert job_store.job("missing") is None


def test_skipped_counters_are_stored_cumulative_per_key() -> None:
    job_store = Store()
    assert job_store.apply(JobEvent(kind="skipped", skipped={"nsfw": 3})) is True
    assert job_store.apply(JobEvent(kind="skipped", skipped={"nsfw": 5, "sandbox": 1})) is True
    assert job_store.state.skipped == {"nsfw": 5, "sandbox": 1}  # the given value wins, nothing is summed
    version = job_store.version
    assert job_store.apply(JobEvent(kind="skipped", skipped={})) is False  # an empty counter set changes nothing
    assert job_store.state.skipped == {"nsfw": 5, "sandbox": 1}
    assert job_store.version == version


def test_job_rows_stay_bounded_by_job_history_dropping_the_oldest() -> None:
    job_store = Store()
    for offset in range(JOB_HISTORY + 50):
        job_store.apply(JobEvent(kind="started", job_id=f"j{offset}"), now=float(offset))
    assert len(job_store.state.jobs) == JOB_HISTORY
    assert [row.job_id for row in job_store.state.jobs][0] == "j50"  # the oldest 50 were dropped
    assert [row.job_id for row in job_store.state.jobs][-1] == f"j{JOB_HISTORY + 49}"


# --- HordeEvent --------------------------------------------------------------------------


@pytest.mark.parametrize("kind", OTHER_KINDS)
def test_horde_payload_kinds_land_in_their_fields_and_report_a_recovered_horde(kind: str) -> None:
    horde_store = Store()
    horde_store.apply(HordeEvent(kind="error", payload=None), now=1.0)
    payload: dict[str, object] = {"kind": kind, "value": 1}
    assert horde_store.apply(HordeEvent(kind=kind, payload=payload), now=7.0) is True
    if kind == "worker":
        assert horde_store.state.worker_record == payload
    else:
        assert getattr(horde_store.state, kind) == payload  # account | performance | modes | news | messages
    assert horde_store.state.horde_stale is False  # the horde answered again: the stale marker goes
    assert horde_store.state.horde_last_ok_ts == 7.0


def test_the_models_event_names_the_models_the_horde_knows() -> None:
    horde_store = Store()
    assert horde_store.state.known_models == frozenset()
    payload = [{"name": "qwen-test", "count": 3}, {"name": 7}, "junk", {}]
    assert horde_store.apply(HordeEvent(kind="models", payload=payload), now=3.0) is True
    assert horde_store.state.known_models == frozenset({"qwen-test"})  # entries without a name are skipped
    version = horde_store.version
    assert horde_store.apply(HordeEvent(kind="models", payload=[{"name": "qwen-test"}]), now=3.0) is False
    assert horde_store.version == version  # the same names at the same time change nothing
    assert horde_store.apply(HordeEvent(kind="models", payload="not a list"), now=3.0) is True
    assert horde_store.state.known_models == frozenset()


def test_worker_payload_can_be_cleared_back_to_none() -> None:
    horde_store = Store()
    horde_store.apply(HordeEvent(kind="worker", payload={"name": "w"}))
    assert horde_store.apply(HordeEvent(kind="worker", payload=None)) is True
    assert horde_store.state.worker_record is None


def test_horde_error_marks_the_state_stale_until_the_horde_answers_again() -> None:
    horde_store = Store()
    assert horde_store.apply(HordeEvent(kind="error", payload=None)) is True
    assert horde_store.state.horde_stale is True
    version = horde_store.version
    assert horde_store.apply(HordeEvent(kind="error", payload="again")) is False  # already stale: no change
    assert horde_store.version == version
    # the monitor's own events are what prove a recovery — here the worker record it polls
    assert horde_store.apply(HordeEvent(kind="worker", payload={"id": "w1"}), now=42.0) is True
    assert horde_store.state.horde_stale is False
    assert horde_store.state.horde_last_ok_ts == 42.0


def test_mark_refresh_stamps_the_time_and_always_moves_the_version() -> None:
    horde_store = Store(now=1.0)
    assert horde_store.state.last_refresh == 1.0
    version = horde_store.version
    horde_store.mark_refresh(9.5)
    assert horde_store.state.last_refresh == 9.5
    assert horde_store.version == version + 1


def test_horde_event_with_a_repeated_payload_changes_nothing() -> None:
    horde_store = Store()
    horde_store.apply(HordeEvent(kind="account", payload={"kudos": 1}), now=1.0)
    version = horde_store.version
    assert horde_store.apply(HordeEvent(kind="account", payload={"kudos": 1}), now=1.0) is False
    assert horde_store.version == version


# --- AlertEvent ------------------------------------------------------------------------------


def test_alerts_append_newest_last_and_replace_by_key_in_place() -> None:
    alert_store = Store()
    first = AlertEvent(level="warning", title="t1", body="b1", key="k1")
    empty = AlertEvent(level="info", title="anon", body="", key="")
    second = AlertEvent(level="error", title="t1 again", body="b2", key="k1")
    alert_store.apply(first)
    alert_store.apply(empty)  # an empty key is stored as-is
    alert_store.apply(second)  # replaces the k1 alert, keeping its position
    assert [alert.key for alert in alert_store.state.alerts] == ["k1", ""]
    assert alert_store.state.alerts[0] is second
    assert alert_store.state.alerts[1] is empty


def test_alerts_stay_bounded_by_alert_history_keeping_the_newest() -> None:
    alert_store = Store()
    for offset in range(ALERT_HISTORY + 10):
        alert_store.apply(AlertEvent(key=f"k{offset}"))
    assert len(alert_store.state.alerts) == ALERT_HISTORY
    assert [alert.key for alert in alert_store.state.alerts] == [
        f"k{offset}" for offset in range(10, ALERT_HISTORY + 10)
    ]


def test_dismiss_alert_removes_by_key_and_reports_whether_it_removed() -> None:
    alert_store = Store()
    alert_store.apply(AlertEvent(key="k1", title="one"))
    alert_store.apply(AlertEvent(key="k2", title="two"))
    assert alert_store.dismiss_alert("k1") is True
    assert [alert.key for alert in alert_store.state.alerts] == ["k2"]
    assert alert_store.dismiss_alert("k1") is False  # already gone
    assert alert_store.dismiss_alert("nope") is False
    assert alert_store.version == 3  # two appends plus one dismissal


# --- LogEvent ----------------------------------------------------------------------------------


def test_log_events_append_and_engine_lines_are_split_without_the_prefix() -> None:
    log_store = Store()
    log_store.apply(LogEvent(level="info", message="worker online"))
    log_store.apply(LogEvent(level="debug", message=f"{ENGINE_LINE_PREFIX}loading model shards"))
    assert [entry.message for entry in log_store.state.logs] == ["worker online", "[engine] loading model shards"]
    assert list(log_store.state.engine_log_tail) == ["loading model shards"]
    log_store.apply(
        LogEvent(level="info", message="prefix mid-sentence [engine] stays")
    )  # only a leading prefix splits
    assert list(log_store.state.engine_log_tail) == ["loading model shards"]


def test_log_and_engine_tail_stay_bounded_dropping_the_oldest() -> None:
    log_store = Store()
    for offset in range(LOG_HISTORY + ENGINE_LOG_TAIL):
        log_store.apply(LogEvent(message=f"{ENGINE_LINE_PREFIX}line{offset}"))
    assert len(log_store.state.logs) == LOG_HISTORY
    assert len(log_store.state.engine_log_tail) == ENGINE_LOG_TAIL
    assert log_store.state.logs[-1].message == f"{ENGINE_LINE_PREFIX}line{LOG_HISTORY + ENGINE_LOG_TAIL - 1}"
    assert list(log_store.state.engine_log_tail)[-1] == f"line{LOG_HISTORY + ENGINE_LOG_TAIL - 1}"
    assert list(log_store.state.engine_log_tail)[0] == f"line{LOG_HISTORY}"


# --- unknown events and version ------------------------------------------------------------------


def test_unknown_event_types_change_nothing_and_do_not_bump_version() -> None:
    quiet_store = Store()
    quiet_store.apply(WorkerEvent(state="online"))  # establish a non-zero version
    version = quiet_store.version
    assert quiet_store.apply(Event()) is False  # the bare base class
    assert quiet_store.apply(object()) is False  # type: ignore[arg-type]  # not even an Event
    assert quiet_store.version == version


# --- direct mutators -----------------------------------------------------------------------------


def test_toggle_privacy_flips_or_sets_and_returns_the_new_value() -> None:
    privacy_store = Store()
    assert privacy_store.state.privacy_show_prompts is False
    assert privacy_store.toggle_privacy() is True  # None flips
    assert privacy_store.toggle_privacy() is False
    assert privacy_store.toggle_privacy(show=True) is True
    version = privacy_store.version
    assert privacy_store.toggle_privacy(show=True) is True  # the value is returned even when unchanged
    assert privacy_store.version == version  # but nothing changed


def test_select_job_reports_whether_the_selection_changed() -> None:
    select_store = Store()
    assert select_store.select_job("j1") is True
    assert select_store.state.selected_job == "j1"
    assert select_store.select_job("j1") is False
    assert select_store.select_job("j2") is True
    assert select_store.select_job(None) is True  # clearing is a change too
    assert select_store.state.selected_job is None
    assert select_store.select_job(None) is False


def test_set_settings_installs_settings_and_the_derived_flags() -> None:
    settings_store = Store()
    settings = Settings()  # attached engine, prompts hidden
    settings_store.set_settings(settings)
    assert settings_store.state.settings is settings
    assert settings_store.state.engine_managed is False
    assert settings_store.state.privacy_show_prompts is False
    managed = Settings(
        worker=WorkerSettings(name="SameWorker"),
        engine=EngineSettings(mode="managed"),
        ui=UiSettings(show_prompts=True),
    )
    assert settings_store.version == 1  # the first install changed something
    settings_store.set_settings(managed)
    assert settings_store.state.engine_managed is True
    assert settings_store.state.privacy_show_prompts is True
    version = settings_store.version
    # WorkerSettings names are random by default, so both objects pin the name to be value-equal:
    equal = Settings(
        worker=WorkerSettings(name="SameWorker"),
        engine=EngineSettings(mode="managed"),
        ui=UiSettings(show_prompts=True),
    )
    settings_store.set_settings(equal)
    assert settings_store.version == version  # equal settings change nothing


def test_set_workers_replaces_the_list_and_does_not_alias_the_callers() -> None:
    workers_store = Store()
    assert workers_store.set_workers([]) is False  # already empty
    records = [{"name": "w1"}]
    assert workers_store.set_workers(records) is True
    assert workers_store.state.workers == [{"name": "w1"}]
    records.append({"name": "w2"})  # the caller mutates its own list, not the store's
    assert workers_store.state.workers == [{"name": "w1"}]
    version = workers_store.version
    assert workers_store.set_workers([{"name": "w1"}]) is False  # same content: no change
    assert workers_store.version == version
