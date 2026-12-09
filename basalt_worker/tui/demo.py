"""A deterministic :class:`~basalt_worker.tui.store.Store` for screenshots and pane tests.

The demo session is fixed by construction: no randomness and no prompt or reply text
(G11) — the job rows and the statistics are metadata only. It is also *true to the
interfaces it shows*: the horde payloads carry the field names of
``docs/horde-swagger.json``, and the job outcomes carry what the two runners really
record. A pane that reads a key the real horde never sends has nothing to find here.

The store describes a healthy managed session two hours old: the engine ready with a
loaded model, the worker online and known to the horde, a ready card, four jobs (a
submitted prompt job, a submitted chat job, a faulted one and one still running), the
owner's account and the key's two workers, the horde's own state, two alerts, skipped
counters and a short log including engine output lines.
"""

from __future__ import annotations

import time

from basalt_worker.config.settings import EngineSettings, Settings, WorkerSettings
from basalt_worker.constants import BRIDGE_AGENT
from basalt_worker.core.faults import FaultReason
from basalt_worker.core.model_card import CardField, EngineFacts, ModelCard
from basalt_worker.core.stats import SessionStats
from basalt_worker.engine.events import (
    AlertEvent,
    CardEvent,
    EngineEvent,
    HordeEvent,
    JobEvent,
    LogEvent,
    StatsEvent,
    WorkerEvent,
)
from basalt_worker.engine.jobs_types import Outcome
from basalt_worker.tui.store import Store

__all__ = ["DEMO_WORKER_NAME", "demo_store"]

#: The worker name the demo session runs under.
DEMO_WORKER_NAME = "BasaltWorker-demo"

#: The engine model id the demo session serves.
DEMO_MODEL = "basalt-demo"

#: The session's start on the monotonic clock: two hours before this module was imported.
#: Read once, so every store built in the same process shares one timeline (and so a job's
#: age reads right against the clock the interface uses).
_T0 = time.monotonic() - 7200.0
_T1 = _T0 + 900.0  # the prompt job
_T2 = _T0 + 1500.0  # the chat job that went well
_T3 = _T0 + 5400.0  # the chat job that faulted
_T4 = _T0 + 7140.0  # the chat job still running
_T5 = _T0 + 7200.0  # now

#: The horde's record of this worker, as ``WorkerDetails`` in the swagger names it.
_DEMO_WORKER_RECORD: dict = {
    "id": "worker-demo",
    "name": DEMO_WORKER_NAME,
    "online": True,
    "type": "text",
    "bridge_agent": BRIDGE_AGENT,
    "owner": "demo-owner",
    "contact": "demo-owner@example.invalid",
    "ipaddr": "203.0.113.7",
    "trusted": True,
    "flagged": False,
    "suspicious": 0,
    "maintenance_mode": False,
    "paused": False,
    "info": "Basalt engine, managed by BasaltWorker",
    "team": {"id": "team-basalt", "name": "basalt"},
    "models": [DEMO_MODEL],
    "threads": 4,
    "uptime": 7180,
    "requests_fulfilled": 97,
    "uncompleted_jobs": 2,
    "nonconformant_replies": 0,
    "performance": "fastest",
    "kudos_rewards": 110.5,
    "kudos_details": {"generated": 101.5, "uptime": 9.0},
    "max_length": 512,
    "max_context_length": 65536,
    "accepts_chat_jobs": True,
    "accepts_prompt_jobs": True,
    "nsfw": False,
    "tokens_generated": 51200,
    "messages": [],
}

#: The key's second worker: offline, in maintenance, with a moderator's note.
_DEMO_SPARE_WORKER: dict = {
    "id": "worker-spare",
    "name": "BasaltWorker-spare",
    "online": False,
    "type": "text",
    "bridge_agent": BRIDGE_AGENT,
    "owner": "demo-owner",
    "trusted": True,
    "flagged": False,
    "suspicious": 0,
    "maintenance_mode": True,
    "paused": False,
    "info": "Spare GPU, off most days",
    "models": ["qwen3-32b"],
    "threads": 2,
    "uptime": 0,
    "requests_fulfilled": 410,
    "uncompleted_jobs": 31,
    "nonconformant_replies": 1,
    "performance": "slow",
    "kudos_rewards": 61.0,
    "kudos_details": {"generated": 61.0, "uptime": 0.0},
    "messages": [{"id": "msg-7", "message": "Please update your bridge.", "origin": "moderator"}],
}


def _demo_outcomes() -> dict[str, Outcome]:
    """The three finished jobs' outcomes, carrying what the runners really record (no text, G11)."""
    return {
        "job-prompt-1": Outcome(
            state="submitted",
            reward=12.5,
            detail="submitted job-prompt-1 (kudos 12.5)",
            usage={"finish_reason": "stop"},
            dropped=["top_k"],
            prep={"action": "adapted", "source": "ChatML", "thinking": "off", "budget_from": "setting"},
            duration_s=41.2,
        ),
        "job-chat-1": Outcome(
            state="submitted",
            submit_body={"finish_reason": "stop"},
            reward=25.0,
            detail="submitted job-chat-1 (kudos 25.0)",
            usage={"prompt_tokens": 612, "completion_tokens": 256},
            duration_s=38.4,
            progress_posts=19,
        ),
        "job-chat-2": Outcome(
            state="faulted",
            fault_reason=FaultReason.GENERATION_ERROR,
            detail="generation_error",
            duration_s=1.0,
        ),
    }


def _demo_stats() -> SessionStats:
    """A :class:`SessionStats` folded from the demo's three finished jobs."""
    outcomes = _demo_outcomes()
    stats = SessionStats.start(_T0)
    for job_id, at in (("job-prompt-1", _T1 + 41.2), ("job-chat-1", _T2 + 38.4), ("job-chat-2", _T3 + 1.0)):
        outcome = outcomes[job_id]
        stats.fold(
            JobEvent(
                ts=at,
                kind=outcome.state,
                job_id=job_id,
                job_kind="prompt" if job_id == "job-prompt-1" else "chat",
                model=DEMO_MODEL,
                kudos=outcome.reward,
                outcome=outcome,
            ),
            at,
        )
    return stats


def demo_store() -> Store:
    """A store populated with a representative session.

    Two calls in one process return equal stores: the timeline is fixed when the module
    is imported, and nothing else is read from the clock. No prompt or reply text
    appears anywhere.

    Returns:
        The populated store (its ``state.settings`` holds the demo :class:`Settings`).
    """
    settings = Settings(
        worker=WorkerSettings(name=DEMO_WORKER_NAME),
        engine=EngineSettings(mode="managed", url="http://127.0.0.1:8080"),
    )
    store = Store(settings, now=_T0)
    apply = store.apply

    # The managed engine is up, serving the demo model with four slots and a 64k context.
    apply(
        EngineEvent(
            ts=_T0,
            state="ready",
            facts=EngineFacts(
                reachable=True,
                is_basalt=True,
                model_id=DEMO_MODEL,
                model_ids=(DEMO_MODEL,),
                n_ctx=65536,
                loaded=True,
                concurrency=4,
                managed=True,
                more_samplers=True,
                version="1.122.1-basalt-raw",
            ),
        )
    )

    # The worker is online, and the horde knows it under its name.
    apply(WorkerEvent(ts=_T0, state="online", detail="popping as BasaltWorker-demo"))
    apply(HordeEvent(ts=_T5, kind="worker", payload=dict(_DEMO_WORKER_RECORD)))

    # The advertisement is ready to pop.
    card = ModelCard(
        fields={
            "models": CardField("models", [DEMO_MODEL], "engine"),
            "max_length": CardField("max_length", 512, "default"),
            "max_context_length": CardField("max_context_length", 65536, "engine"),
            "threads": CardField("threads", 4, "engine"),
        },
        engine_model_id=DEMO_MODEL,
    )
    apply(CardEvent(ts=_T0, card=card, pop_body={"models": [DEMO_MODEL]}, ready=True, reason=""))

    # Job history: a submitted prompt job, a submitted chat job, a faulted one and one running.
    for started in (
        JobEvent(
            ts=_T1, kind="started", job_id="job-prompt-1", job_kind="prompt", model=DEMO_MODEL, detail="streaming"
        ),
        JobEvent(ts=_T2, kind="started", job_id="job-chat-1", job_kind="chat", model=DEMO_MODEL, detail="streaming"),
        JobEvent(ts=_T2 + 20.0, kind="progress", job_id="job-chat-1", detail="half done"),
        JobEvent(ts=_T3, kind="started", job_id="job-chat-2", job_kind="chat", model=DEMO_MODEL, detail="streaming"),
        JobEvent(ts=_T4, kind="started", job_id="job-chat-3", job_kind="chat", model=DEMO_MODEL, detail="streaming"),
    ):
        apply(started, now=started.ts)
    outcomes = _demo_outcomes()
    for job_id, at in (("job-prompt-1", _T1 + 41.2), ("job-chat-1", _T2 + 38.4), ("job-chat-2", _T3 + 1.0)):
        outcome = outcomes[job_id]
        apply(
            JobEvent(
                ts=at,
                kind=outcome.state,
                job_id=job_id,
                job_kind="prompt" if job_id == "job-prompt-1" else "chat",
                model=DEMO_MODEL,
                kudos=outcome.reward,
                outcome=outcome,
            ),
            now=at,
        )

    # Session statistics, folded from the same terminal events and snapshotted now.
    apply(StatsEvent(ts=_T5, snapshot=_demo_stats().to_snapshot(_T5)))

    # Horde payloads, each under the field names of its schema in the swagger snapshot.
    apply(
        HordeEvent(
            ts=_T5,
            kind="account",
            payload={
                "username": "demo-owner",
                "id": 1001,
                "kudos": 1234.5,
                "evaluating_kudos": 0.0,
                "concurrency": 4,
                "worker_invited": 2,
                "moderator": False,
                "kudos_details": {
                    "accumulated": 900.0,
                    "gifted": 100.0,
                    "received": 234.5,
                    "recurring": 0.0,
                    "awarded": 0.0,
                    "admin": 0.0,
                    "donated": 0.0,
                    "styled": 0.0,
                },
                "worker_count": 2,
                "trusted": True,
                "flagged": False,
                "suspicious": 0,
                "contact": "demo-owner@example.invalid",
                "account_age": 400,
                "usage": {"megapixelsteps": 0.0, "requests": 410},
                "contributions": {"megapixelsteps": 0.0, "fulfillments": 97},
            },
        )
    )
    apply(
        HordeEvent(
            ts=_T5,
            kind="performance",
            payload={
                "queued_requests": 4120,
                "queued_text_requests": 12,
                "worker_count": 321,
                "text_worker_count": 180,
                "thread_count": 2400,
                "text_thread_count": 900,
                "queued_tokens": 54000.0,
                "past_minute_tokens": 88000.0,
            },
        )
    )
    apply(
        HordeEvent(
            ts=_T5,
            kind="modes",
            payload={"maintenance_mode": False, "invite_only_mode": False, "raid_mode": False},
        )
    )
    apply(
        HordeEvent(
            ts=_T5,
            kind="news",
            payload=[
                {
                    "date_published": "2026-12-01",
                    "newspiece": "Basalt 1.122 keeps stop strings; workers on 1.121 lack trim_stop.",
                    "importance": "medium",
                    "tags": ["basalt"],
                    "title": "Basalt 1.122 released",
                    "more_info_urls": [],
                },
                {
                    "date_published": "2026-11-24",
                    "newspiece": "The horde restarts at 04:00 UTC; expect a short outage.",
                    "importance": "low",
                    "tags": ["maintenance"],
                    "title": "Maintenance window",
                    "more_info_urls": [],
                },
            ],
        )
    )
    apply(
        HordeEvent(
            ts=_T5,
            kind="messages",
            payload=[{"worker_id": "worker-demo", "message": "Welcome to the horde.", "origin": "system", "expiry": 0}],
        )
    )
    apply(
        HordeEvent(
            ts=_T5,
            kind="models",
            payload=[
                {"name": DEMO_MODEL, "count": 3, "queued": 1, "performance": 4.2},
                {"name": "qwen3-32b", "count": 41, "queued": 120, "performance": 2.9},
            ],
        )
    )
    store.set_workers([dict(_DEMO_WORKER_RECORD), dict(_DEMO_SPARE_WORKER)])

    # Two active alerts and the skip counters of the last pop answers (the horde's own reasons).
    apply(
        AlertEvent(
            ts=_T3,
            level="warning",
            title="Old Basalt build",
            body="Basalt 1.121 lacks trim_stop; consider updating.",
            key="basalt-version",
        )
    )
    apply(
        AlertEvent(
            ts=_T5,
            level="info",
            title="Horde maintenance soon",
            body="The horde restarts at 04:00 UTC.",
            key="horde-news",
        )
    )
    apply(JobEvent(ts=_T5, kind="skipped", skipped={"models": 4, "max_length": 2, "bridge_version": 1}))

    # A dozen log lines, three of them engine output (the store splits those into its tail).
    for ts, level, message in (
        (_T0, "info", "BasaltWorker session starts"),
        (_T0, "info", "settings loaded; worker BasaltWorker-demo, managed engine"),
        (_T0, "info", "[engine] launching Basalt"),
        (_T0, "info", "[engine] model basalt-demo loaded"),
        (_T0, "info", "[engine] 4 serving slots"),
        (_T0, "info", "worker online; popping for chat and prompt jobs"),
        (_T1 + 41.2, "info", "prompt job job-prompt-1 submitted (12.5 kudos)"),
        (_T2 + 38.4, "info", "chat job job-chat-1 submitted (25.0 kudos)"),
        (_T3 + 1.0, "warning", "chat job job-chat-2 faulted: generation_error"),
        (_T3 + 1.0, "info", "worker keeps popping after one fault"),
        (_T4, "info", "chat job job-chat-3 started"),
        (_T5, "info", "skip counters: models=4, max_length=2, bridge_version=1"),
    ):
        apply(LogEvent(ts=ts, level=level, message=message))

    return store
