"""Prompt-job runner (plan §3.5 W2A): the asyncio port of the legacy bridge's ``run_prompt_job``,
``stream_raw``, ``_raw_request`` and ``fallback_prompt``.

A horde prompt job (``ctx.kind == "prompt"``) carries a raw KoboldAI payload. The runner
classifies the prompt against the client format tables (``core.prompt_adapter.rewrite``):
an instruct prompt is rendered with the served model's own chat template
(``POST /apply-template``) and its continuation is rewritten back into the client's format,
while anything else — and any template render that fails — is sent as the client wrote it.
The payload is mapped onto the raw endpoint body (``core.prompt_jobs.build_raw_request``),
the response streams from ``POST /api/extra/generate/stream`` under the bridge-side
cut-offs (job deadline, runaway cap, thinking budget), the KoboldAI output rules apply
(stop backfill, output flags, empty-generation retry) and the runner submits
``{id, generation, seed}`` — or faults the job with the right reason. Events and logs carry
lengths, ids and kinds, never prompt or reply text (G11). A popped job is always answered:
an unexpected exception faults the job before it surfaces.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from basalt_worker.adapters.basalt_client import BasaltError
from basalt_worker.adapters.horde_client import HordeError
from basalt_worker.core import prompt_adapter
from basalt_worker.core.faults import FaultReason, fault_body
from basalt_worker.core.prompt_jobs import RawBuild, build_raw_request
from basalt_worker.core.samplers import (
    MORE_SAMPLERS_KEYS,
    TOP_K_NARROW,
    apply_output_flags,
    backfill_stop,
    unsupported_sampler_notes,
)
from basalt_worker.core.thinking import THINK_CLOSE, strip_think, thinking_is_open
from basalt_worker.engine import capabilities
from basalt_worker.engine.events import JobEvent, LogEvent
from basalt_worker.engine.jobs_types import JobContext, Outcome
from basalt_worker.engine.submit import SUBMIT_ATTEMPTS, submit_with_retry

if TYPE_CHECKING:
    from basalt_worker.config.settings import Settings
    from basalt_worker.core.prompt_adapter import AdapterSet

_SEED_MAX = 2**31 - 1  # the worker chooses the seed itself and reports it on submit
_CANCEL_SUBMIT_BUDGET_S = 5.0  # seconds a cancelled job may spend on its best-effort fault submit


async def run_prompt_job(ctx: JobContext) -> Outcome:
    """Run one horde prompt job end to end and return its Outcome.

    An ``asyncio.CancelledError`` (the supervisor cancelling a drained job) is answered with a
    best-effort fault submit and the faulted JobEvent, then re-raised; nothing else escapes.
    """
    start = time.monotonic()
    try:
        return await _run_prompt_job(ctx, start)
    except asyncio.CancelledError:
        body = fault_body(ctx.job_id, FaultReason.GENERATION_ERROR)
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(ctx.horde.submit(body)), _CANCEL_SUBMIT_BUDGET_S)
        outcome = Outcome(
            state="faulted",
            submit_body=body,
            fault_reason=FaultReason.GENERATION_ERROR,
            detail="cancelled by the supervisor",
            duration_s=time.monotonic() - start,
        )
        await ctx.bus.publish(
            JobEvent(
                kind="faulted",
                job_id=ctx.job_id,
                job_kind="prompt",
                model=ctx.model,
                detail=outcome.detail,
                outcome=outcome,
            )
        )
        raise
    except Exception as exc:
        # A popped job must never be left unanswered (the horde auto-maintains a worker that drops
        # 20 jobs an hour), so it is faulted first; the error itself still surfaces through the pool.
        await _fault(
            ctx,
            FaultReason.GENERATION_ERROR,
            f"internal error: {type(exc).__name__}",
            prep={},
            dropped=[],
            start=start,
        )
        raise


def fallback_prompt(
    prep: Mapping[str, Any],
    original: str,
    build: RawBuild,
    adapters: AdapterSet,
) -> tuple[str, str] | None:
    """(prompt, note) for the single retry of an empty generation, or None when the first
    request already ran on the fallback's form.

    Port of the legacy rules: a plain prompt that ended at once is retried as one user turn
    with the thinking switched off; a prompt from another instruct format is retried exactly
    as the client wrote it; the target format's own turns get a fresh assistant turn;
    anything else is retried as it came with an empty think block appended. ``build`` is
    accepted for parity with the legacy request-based signature — the rules depend only on
    ``prep``, ``original`` and the adapter tables.
    """
    text = original.rstrip()
    target = adapters.target
    if prep.get("action") in ("adapted", "prefilled") and not prep.get("source"):
        return prompt_adapter.render([("user", text)], adapters.nothink), "as one user turn, thinking off"
    if prep.get("action") == "adapted":
        source = prompt_adapter.detect(text, adapters.candidates)
        if source is not None and not prompt_adapter.same_markers(source, target):
            return text, "with the prompt as the client wrote it"
    if prep.get("action") == "kept" and prep.get("thinking") == "off":
        return None
    turns, _ = prompt_adapter.parse(text, target) if prep.get("source") else (None, False)
    if turns:
        again = (
            prompt_adapter.render(turns, adapters.nothink).rstrip()
            + target.assistant_end
            + adapters.nothink.assistant_start
        )
        return again, "with a new assistant turn"
    return text + prompt_adapter.THINK_OFF, "as it came with the thinking switched off"


def adapter_set(settings: Settings) -> AdapterSet:
    """The instruct tables for one serving decision, cached on the settings that name them:
    the bundled tables plus ``settings.adapters.extra_dirs`` (a later directory wins)."""
    return _adapter_set_cached(settings.adapters.target, tuple(settings.adapters.extra_dirs))


@functools.cache
def _adapter_set_cached(target: str, extra_dirs: tuple[str, ...]) -> AdapterSet:
    """Load the adapter tables once per (target, extra dirs) key."""
    return prompt_adapter.load(target=target, extra_dirs=[Path(directory) for directory in extra_dirs])


def classify_fault(error: BasaltError) -> FaultReason:
    """The fault reason for a refused engine call: a prompt the engine cannot serve at all is
    the requester's fault (overflow, unbuildable grammar); everything else is the worker's."""
    if error.kind == "overflow":
        return FaultReason.PROMPT_OVERFLOW
    if error.kind == "grammar":
        return FaultReason.UNBUILDABLE_GRAMMAR
    return FaultReason.GENERATION_ERROR


async def _run_prompt_job(ctx: JobContext, start: float) -> Outcome:
    """The body of :func:`run_prompt_job`, everything except the cancellation guard.

    The rewriter and the template snapshot are imported here rather than at module import:
    the two modules land with their own slices, and a module-level import would break
    collection while they do not exist yet.
    """
    from basalt_worker.core.prompt_adapter.rewrite import (
        classify_incoming,
        engine_stops,
        messages_for_template,
        rewrite_continuation,
        thinking_kwargs,
    )
    from basalt_worker.engine.template_snapshot import current, refresh

    payload = ctx.pop.get("payload") or {}
    original = str(payload.get("prompt") or "")
    settings = ctx.settings
    caps = capabilities.CAPABILITIES
    if not original.strip():
        return await _fault(ctx, None, "empty prompt", prep={}, dropped=[], start=start)
    try:
        max_length_hint = int(payload.get("max_length") or 80)
    except (TypeError, ValueError):
        max_length_hint = 80
    default_budget = 0 if settings.worker.prompt_thinking == "off" else None
    candidates = adapter_set(settings).candidates
    incoming = classify_incoming(original, candidates)
    budget, why = prompt_adapter.budget_of(payload, max_length_hint, default_budget)
    thinking = "off" if budget == 0 else "budget" if budget else "unrestricted"
    snapshot = current(ctx.basalt)
    if snapshot is None:
        snapshot = await refresh(ctx.basalt)
    client_stops = [stop for stop in (payload.get("stop_sequence") or []) if stop]
    source = None
    if incoming.action == "adapt" and snapshot is not None and snapshot.markers is not None:
        source = next((table for table in candidates if table.name == incoming.source_name), None)
    info: dict[str, Any] = {
        "action": "passthrough",
        "source": incoming.source_name,
        "thinking": thinking,
        "budget_from": why,
    }
    prepared = original.rstrip()
    if source is not None and snapshot is not None and snapshot.markers is not None:
        stops, backfill = engine_stops(client_stops, source, snapshot.markers)
        kwargs = thinking_kwargs(budget, payload)
        try:
            rendered = await ctx.basalt.apply_template(
                messages_for_template(incoming.turns), chat_template_kwargs=kwargs or None
            )
        except Exception as exc:  # BasaltError included: a refused render is not the requester's fault
            message = f"job {ctx.job_id}: template render failed ({type(exc).__name__})"
            await ctx.bus.publish(LogEvent(level="warning", message=message))
            info["reason"] = "apply-template failed"
            prepared = original.rstrip()
            stops, backfill = client_stops, {}
        else:
            prepared = rendered
            info["action"] = "engine"
    else:
        stops, backfill = client_stops, {}
    mapped = {**payload, "max_length": max_length_hint, "stop_sequence": stops}
    seed = random.randint(1, _SEED_MAX)
    build = build_raw_request(
        mapped,
        prompt=prepared,
        think_budget=budget,
        seed=seed,
        max_length_cap=caps.max_length,
        more_samplers=caps.more_samplers,
        engine_keeps_stop=caps.engine_keeps_stop,
    )
    if build.dropped:
        notes = unsupported_sampler_notes(payload)
        if settings.worker.sampler_policy == "strict" and notes:
            detail = f"unsupported samplers: {'; '.join(notes)} (sampler policy strict)"
            return await _fault(ctx, None, detail, prep=info, dropped=build.dropped, start=start)
        await ctx.bus.publish(LogEvent(level="info", message=f"job {ctx.job_id}: dropped {'; '.join(build.dropped)}"))
    await ctx.bus.publish(
        JobEvent(
            kind="started",
            job_id=ctx.job_id,
            job_kind="prompt",
            model=ctx.model,
            detail=f"{build.request['max_length']} tokens",
        )
    )
    generated = await _generate(ctx, build, prepared, info, payload=mapped, start=start)
    if isinstance(generated, Outcome):
        return generated
    text, finish = generated["text"], generated["finish"]

    budgeted = bool(build.think_budget) or info.get("thinking") == "unrestricted"
    if budgeted:
        # the thinking is the worker's business: the client asked for text
        answer = strip_think(text)
        text = answer if answer else ("" if thinking_is_open(text) else text)
    if not text.strip() and finish == "stop":
        # the first sampled token was the end-of-turn token: retry once, never rendered again
        if info["action"] == "engine":
            retry_prompt, note = original.rstrip(), "with the prompt as the client wrote it"
        else:
            retry_prompt, note = (
                original.rstrip() + prompt_adapter.THINK_OFF,
                "as it came with the thinking switched off",
            )
        await ctx.bus.publish(
            LogEvent(level="info", message=f"job {ctx.job_id}: empty generation; retrying once {note}")
        )
        retry_mapped = {**payload, "max_length": max_length_hint, "stop_sequence": client_stops}
        seed = random.randint(1, _SEED_MAX)
        retry_build = build_raw_request(
            retry_mapped,
            prompt=retry_prompt,
            think_budget=0,
            seed=seed,
            max_length_cap=caps.max_length,
            more_samplers=capabilities.CAPABILITIES.more_samplers,
            engine_keeps_stop=caps.engine_keeps_stop,
        )
        retried = await _generate(ctx, retry_build, retry_prompt, info, payload=retry_mapped, start=start)
        if isinstance(retried, Outcome):
            return retried
        text, finish = retried["text"], retried["finish"]
        if not text.strip():
            return await _fault(ctx, None, "empty generation", prep=info, dropped=build.dropped, start=start)
        stops, backfill = client_stops, {}  # the retry is the client's own text: no translation left
        info["action"] = "passthrough"
    markers = snapshot.markers if info["action"] == "engine" and snapshot is not None else None
    if markers is not None and source is not None and caps.engine_keeps_stop:
        # The engine left our stop in the text. Cut a model marker only — a stop the client
        # wrote, on a prompt we did not rewrite, stays as the engine returned it.
        model_stops = set(backfill)
        model_stops.add(markers.user_start)
        for stop in sorted((item for item in model_stops if item), key=len, reverse=True):
            if text.endswith(stop):
                text = text[: -len(stop)]
                break
    if markers is not None and source is not None:
        text = rewrite_continuation(text, source, markers)
    text = apply_output_flags(text, payload)
    # The engine stripped the stop (older builds). Put the client's own string back, never the
    # model's, and only when that one stop is the only one we sent — an extra next-speaker
    # marker makes it impossible to know which one fired. A marker already rewritten onto the
    # end is not appended a second time.
    if (
        not caps.engine_keeps_stop
        and finish == "stop"
        and len(client_stops) == 1
        and len(stops) == 1
        and not text.endswith(client_stops[0])
    ):
        text = backfill_stop(text, client_stops, finish)
    if not text.strip():
        return await _fault(
            ctx, None, "empty generation after output flags", prep=info, dropped=build.dropped, start=start
        )

    body = {"id": ctx.job_id, "generation": text, "seed": seed}
    try:
        reward = await submit_with_retry(ctx.horde, body, deadline=ctx.deadline, on_retry=_retry_logger(ctx))
    except HordeError as exc:
        detail = f"submit refused (status {exc.status}, rc {exc.rc})"
        return await _fault(ctx, FaultReason.GENERATION_ERROR, detail, prep=info, dropped=build.dropped, start=start)
    if reward is None:
        outcome = Outcome(
            state="abandoned",
            submit_body=body,
            detail="job went stale before submit",
            dropped=build.dropped,
            prep=_public_prep(info),
            duration_s=time.monotonic() - start,
        )
        await ctx.bus.publish(
            JobEvent(
                kind="abandoned",
                job_id=ctx.job_id,
                job_kind="prompt",
                model=ctx.model,
                detail=outcome.detail,
                kudos=reward,
                outcome=outcome,
            )
        )
        return outcome
    outcome = Outcome(
        state="submitted",
        submit_body=body,
        reward=reward,
        usage={"finish_reason": finish},
        dropped=build.dropped,
        prep=_public_prep(info),
        duration_s=time.monotonic() - start,
    )
    await ctx.bus.publish(LogEvent(level="info", message=f"submitted generation {ctx.job_id} (kudos {reward})"))
    await ctx.bus.publish(
        JobEvent(
            kind="submitted",
            job_id=ctx.job_id,
            job_kind="prompt",
            model=ctx.model,
            detail=outcome.detail,
            kudos=reward,
            outcome=outcome,
        )
    )
    return outcome


async def _generate(
    ctx: JobContext,
    build: RawBuild,
    prepared: str,
    info: dict[str, Any],
    *,
    payload: Mapping[str, Any],
    start: float,
) -> dict[str, str] | Outcome:
    """Stream one raw completion under the bridge-side cut-offs.

    Returns ``{"text", "finish"}`` on success, or the already-reported faulted Outcome. The
    stream is cut at the job deadline, at the runaway cap (``max_length`` plus a quarter, at
    least 16 more pieces) and at the thinking budget while the model is still inside its
    think block; a budget cut closes the block in the prompt and generates the answer with a
    second, resumed request whose pieces replace the first stream's.
    """
    caps = capabilities.CAPABILITIES
    if time.monotonic() >= ctx.deadline:
        detail = "deadline passed before generation started"
        return await _fault(ctx, FaultReason.GENERATION_ERROR, detail, prep=info, dropped=build.dropped, start=start)
    max_length = int(build.request["max_length"])
    cap = max_length + max(16, max_length // 4)
    budget = build.think_budget
    cuts: list[str] = []

    def cut(pieces: list[str]) -> bool:
        """The client-side cut-offs, evaluated by the stream after every piece; records which fired."""
        reason = ""
        if time.monotonic() >= ctx.deadline:
            reason = "deadline"
        elif len(pieces) >= cap:
            reason = "cap"
        elif budget and len(pieces) >= budget and thinking_is_open("".join(pieces)):
            reason = "budget"
        if not reason:
            return False
        cuts.append(reason)
        return True

    def rebuild(current: dict[str, Any]) -> dict[str, Any]:
        """The same request without the optional samplers (the engine refused them)."""
        return build_raw_request(
            payload,
            prompt=prepared,
            think_budget=build.think_budget,
            seed=int(current["seed"]),
            max_length_cap=caps.max_length,
            more_samplers=False,
            engine_keeps_stop=caps.engine_keeps_stop,
        ).request

    streamed = await _stream_raw(
        ctx, build.request, cut, start=start, prep=info, dropped=build.dropped, rebuild=rebuild
    )
    if isinstance(streamed, Outcome):
        return streamed
    pieces = streamed.pieces
    if streamed.stopped and cuts and cuts[-1] == "budget":
        rest = max(16, max_length - len(pieces))
        await ctx.bus.publish(
            LogEvent(
                level="warning",
                message=f"job {ctx.job_id}: thinking budget of {budget} tokens reached; closing the think block",
            )
        )
        follow = {
            **streamed.request,
            "prompt": prepared + "".join(pieces) + THINK_CLOSE + "\n\n",
            "max_length": rest,
            "seed": int(streamed.request["seed"]) + 1,
        }
        answer_cap = rest + max(16, rest // 4)
        answer_cuts: list[str] = []

        def cut_answer(answer: list[str]) -> bool:
            """The resumed answer is cut by the deadline or its own cap only."""
            reason = ""
            if time.monotonic() >= ctx.deadline:
                reason = "deadline"
            elif len(answer) >= answer_cap:
                reason = "cap"
            if not reason:
                return False
            answer_cuts.append(reason)
            return True

        resumed = await _stream_raw(
            ctx,
            follow,
            cut_answer,
            start=start,
            prep=info,
            dropped=build.dropped,
            rebuild=lambda req: {k: v for k, v in req.items() if k not in MORE_SAMPLERS_KEYS},
        )
        if isinstance(resumed, Outcome):
            return resumed
        pieces = resumed.pieces
        if resumed.stopped and answer_cuts:
            message = f"job {ctx.job_id}: cut the raw stream at the {answer_cuts[-1]}"
            await ctx.bus.publish(LogEvent(level="info", message=message))
        streamed = resumed
    elif streamed.stopped and cuts:
        message = f"job {ctx.job_id}: cut the raw stream at the {cuts[-1]}"
        await ctx.bus.publish(LogEvent(level="info", message=message))
    finish = "length" if streamed.stopped else streamed.finish_reason or "stop"
    return {"text": "".join(pieces), "finish": finish}


@dataclass(slots=True)
class _Streamed:
    """What one successful raw stream produced, plus the request it actually ran on."""

    pieces: list[str]
    finish_reason: str | None
    stopped: bool
    request: dict[str, Any]


async def _stream_raw(
    ctx: JobContext,
    request: dict[str, Any],
    stop_when: Callable[[list[str]], bool],
    *,
    start: float,
    prep: Mapping[str, Any],
    dropped: list[str],
    rebuild: Callable[[dict[str, Any]], dict[str, Any]],
) -> _Streamed | Outcome:
    """One raw stream with the sampler-gate retry, one attempt per refusal kind: the optional
    samplers are dropped when the server runs without ``--more-samplers`` (``rebuild`` makes
    the replacement request so continuation prompts keep their shape) and ``top_k`` is
    clamped to 64; every other refusal faults the job through :func:`classify_fault`."""
    attempt = 0
    while True:
        attempt += 1
        result = await ctx.basalt.raw_stream(request, request_id=ctx.job_id, stop_when=stop_when)
        error = result.error
        if error is None:
            return _Streamed(
                pieces=result.pieces, finish_reason=result.finish_reason, stopped=result.stopped, request=request
            )
        if attempt == 1 and error.kind == "more_samplers":
            capabilities.CAPABILITIES.more_samplers = False  # this server runs without --more-samplers
            request = rebuild(request)
            continue
        if attempt == 1 and error.kind == "top_k_clamp":
            request["top_k"] = TOP_K_NARROW
            continue
        detail = f"{error.kind} (status {error.status})"
        return await _fault(ctx, classify_fault(error), detail, prep=prep, dropped=dropped, start=start)


async def _fault(
    ctx: JobContext,
    reason: FaultReason | None,
    detail: str,
    *,
    prep: Mapping[str, Any],
    dropped: list[str],
    start: float,
) -> Outcome:
    """Fault the job: submit the fault body, publish the faulted JobEvent and return the Outcome.

    Like the legacy bridge, an engine refusal travels with its reason (``prompt_overflow``,
    ``unbuildable_grammar``, ``generation_error``) while a bridge-side verdict — an empty
    prompt or generation, the strict sampler policy — carries none. The horde ignores the
    field on prompt jobs today, but the reason stays on the wire as the reference put it.
    A HordeError on the fault submit is logged and otherwise ignored: the job may have gone
    stale or been submitted elsewhere between pop and fault.
    """
    body = fault_body(ctx.job_id, reason)
    try:
        await submit_with_retry(ctx.horde, body, on_retry=_retry_logger(ctx))
    except HordeError as exc:
        message = f"job {ctx.job_id}: fault submit refused (status {exc.status}, rc {exc.rc}); the job may be stale"
        await ctx.bus.publish(LogEvent(level="warning", message=message))
    outcome = Outcome(
        state="faulted",
        submit_body=body,
        fault_reason=reason,
        detail=detail,
        dropped=list(dropped),
        prep=_public_prep(prep),
        duration_s=time.monotonic() - start,
    )
    await ctx.bus.publish(
        JobEvent(
            kind="faulted",
            job_id=ctx.job_id,
            job_kind="prompt",
            model=ctx.model,
            detail=detail,
            outcome=outcome,
        )
    )
    return outcome


def _retry_logger(ctx: JobContext) -> Callable[[HordeError, int, float], Awaitable[None]]:
    """The ``on_retry`` hook for one job's submissions: a warning on the job's bus before each sleep.

    The message carries ids and status metadata only — never prompt or reply text (G11).
    """

    async def on_retry(error: HordeError, attempt: int, delay: float) -> None:
        message = (
            f"job {ctx.job_id}: submit refused (status {error.status}, rc {error.rc}); "
            f"retrying in {delay:g} s (attempt {attempt}/{SUBMIT_ATTEMPTS})"
        )
        await ctx.bus.publish(LogEvent(level="warning", message=message))

    return on_retry


def _public_prep(prep: Mapping[str, Any]) -> dict[str, Any]:
    """The adaptation info an Outcome may carry: everything except the original prompt (G11)."""
    return {key: value for key, value in prep.items() if key != "original"}
