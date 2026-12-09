"""A deterministic :class:`~basalt_worker.tui.store.Store` for screenshots and pane tests.

Everything here is fixed by construction: no randomness, no wall-clock reads, and no
prompt or reply text (G11) — the job rows and the statistics are metadata only. The
store describes a healthy managed session: the engine ready with a loaded model, the
worker online, a ready card, a small job history (one submitted prompt job, one
submitted chat job with a prep/usage outcome, one faulted job), horde payloads, two
alerts, a skipped counter and a short log including engine output lines.
"""

from __future__ import annotations

from basalt_worker.config.settings import EngineSettings, Settings, WorkerSettings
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

# A fixed monotonic timeline so two calls build equal stores: the session starts at
# 1000.0 and every event below happens at one of the stamps after it.
_T0 = 1000.0
_T1 = 1002.0
_T2 = 1005.0
_T3 = 1008.0
_T4 = 1010.0


def _demo_stats() -> SessionStats:
    """A :class:`SessionStats` folded from the demo's three finished jobs."""
    stats = SessionStats.start(_T0)
    stats.fold(
        JobEvent(ts=_T1, kind="submitted", job_id="job-prompt-1", job_kind="prompt", model=DEMO_MODEL, kudos=12.5),
        _T1,
    )
    stats.fold(
        JobEvent(
            ts=_T2,
            kind="submitted",
            job_id="job-chat-1",
            job_kind="chat",
            model=DEMO_MODEL,
            outcome=Outcome(
                state="submitted",
                reward=25.0,
                detail="submitted",
                prep={"adapter": "ChatML", "messages": 2},
                usage={"prompt_tokens": 128, "generation_tokens": 256},
                duration_s=3.2,
            ),
        ),
        _T2,
    )
    stats.fold(
        JobEvent(
            ts=_T3,
            kind="faulted",
            job_id="job-chat-2",
            job_kind="chat",
            model=DEMO_MODEL,
            outcome=Outcome(state="faulted", fault_reason=FaultReason.GENERATION_ERROR, duration_s=1.0),
        ),
        _T3,
    )
    return stats


def demo_store() -> Store:
    """A store populated with a representative session, deterministically.

    Two calls return stores that compare equal on :attr:`~basalt_worker.tui.store.Store.version`,
    on the job rows, on the pills' states and on every other reduced value: no clock, no
    randomness, no prompt or reply text anywhere.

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
                version="1.122.1-basalt-raw",
            ),
        )
    )

    # The worker is online and the horde knows it.
    apply(WorkerEvent(ts=_T0, state="online"))
    apply(
        HordeEvent(
            ts=_T0,
            kind="worker",
            payload={
                "id": "worker-demo",
                "name": DEMO_WORKER_NAME,
                "online": True,
                "maintenance": False,
                "paused": False,
                "info": "Basalt engine, managed by BasaltWorker",
            },
        )
    )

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

    # Job history: a submitted prompt job, a submitted chat job (prep + usage) and a faulted one.
    for started in (
        JobEvent(
            ts=_T1, kind="started", job_id="job-prompt-1", job_kind="prompt", model=DEMO_MODEL, detail="streaming"
        ),
        JobEvent(ts=_T1, kind="started", job_id="job-chat-1", job_kind="chat", model=DEMO_MODEL, detail="streaming"),
        JobEvent(ts=_T2, kind="progress", job_id="job-chat-1", detail="half done"),
        JobEvent(ts=_T3, kind="started", job_id="job-chat-2", job_kind="chat", model=DEMO_MODEL, detail="streaming"),
    ):
        apply(started, now=started.ts)
    apply(
        JobEvent(ts=_T1, kind="submitted", job_id="job-prompt-1", job_kind="prompt", model=DEMO_MODEL, kudos=12.5),
        now=_T1,
    )
    apply(
        JobEvent(
            ts=_T2,
            kind="submitted",
            job_id="job-chat-1",
            job_kind="chat",
            model=DEMO_MODEL,
            outcome=Outcome(
                state="submitted",
                reward=25.0,
                detail="submitted",
                prep={"adapter": "ChatML", "messages": 2},
                usage={"prompt_tokens": 128, "generation_tokens": 256},
                duration_s=3.2,
            ),
        ),
        now=_T2,
    )
    apply(
        JobEvent(
            ts=_T3,
            kind="faulted",
            job_id="job-chat-2",
            job_kind="chat",
            model=DEMO_MODEL,
            outcome=Outcome(state="faulted", fault_reason=FaultReason.GENERATION_ERROR, duration_s=1.0),
        ),
        now=_T3,
    )

    # Session statistics, folded from the same terminal events and snapshotted at a fixed time.
    apply(StatsEvent(ts=_T4, snapshot=_demo_stats().to_snapshot(_T4)))

    # Horde payloads: the owner account, the horde's own counters and switches, one news
    # item, one moderator message and the models the horde currently knows.
    apply(HordeEvent(ts=_T0, kind="account", payload={"username": "demo-owner", "kudos": 1234.5, "trusted": True}))
    apply(
        HordeEvent(
            ts=_T0, kind="performance", payload={"queued_requests": 12, "workers_online": 321, "past_minute": 88}
        )
    )
    apply(HordeEvent(ts=_T0, kind="modes", payload={"maintenance": False, "invite_only": False, "raid": False}))
    apply(
        HordeEvent(
            ts=_T0,
            kind="news",
            payload=[
                {
                    "id": "news-1",
                    "title": "New Basalt release",
                    "body": "Basalt 1.122 keeps stop strings.",
                    "date_published": "2026-12-01",
                }
            ],
        )
    )
    apply(
        HordeEvent(
            ts=_T0, kind="messages", payload=[{"id": "msg-1", "message": "Welcome to the horde.", "validity": "active"}]
        )
    )
    apply(HordeEvent(ts=_T0, kind="models", payload=[{"name": DEMO_MODEL}, {"name": "qwen3-32b"}]))

    # Two active alerts and the skip counters of the last pop answers.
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
            ts=_T4,
            level="info",
            title="Horde maintenance soon",
            body="The horde restarts at 04:00 UTC.",
            key="horde-news",
        )
    )
    apply(JobEvent(ts=_T4, kind="skipped", skipped={"queue_full": 3, "mg_size": 2}))

    # A dozen log lines, three of them engine output (the store splits those into its tail).
    for ts, level, message in (
        (_T0, "info", "BasaltWorker session starts"),
        (_T0, "info", "settings loaded; worker BasaltWorker-demo, managed engine"),
        (_T0, "info", "[engine] launching Basalt"),
        (_T0, "info", "[engine] model basalt-demo loaded"),
        (_T0, "info", "[engine] 4 serving slots"),
        (_T0, "info", "worker online; popping for chat and prompt jobs"),
        (_T1, "info", "prompt job job-prompt-1 submitted (12.5 kudos)"),
        (_T2, "info", "chat job job-chat-1 submitted (25.0 kudos)"),
        (_T3, "warning", "chat job job-chat-2 faulted: generation_error"),
        (_T3, "info", "worker keeps popping after one fault"),
        (_T4, "info", "skip counters: queue_full=3, mg_size=2"),
        (_T4, "info", "next models refresh in 5 minutes"),
    ):
        apply(LogEvent(ts=ts, level=level, message=message))

    return store
