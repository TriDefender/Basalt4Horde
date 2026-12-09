"""The chat-job runner (plan §3.5 ``run_chat_job``): one horde chat job from pop payload to submit.

The runner streams Basalt's ``POST /v1/chat/completions``, forwards the deltas to the horde's
``/api/v2/generate/text/progress`` endpoint while generating (each accepted post extends the
lease — this is what keeps a streaming job alive), assembles the reply, enforces the two
guarantees the bridge advertises (``tool_choice_enforced``, ``structured_output_enforced``)
and submits the message — or faults the job with the reason the horde expects. The asyncio
port of the legacy ``run_chat_job`` / ``stream_chat`` / ``reasoning_only_retry`` /
``submit_chat_message`` quartet, split around the pure helpers in
:mod:`basalt_worker.core.chat_jobs` and :mod:`basalt_worker.core.enforce`.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

import httpx

from basalt_worker.adapters.basalt_client import BasaltError
from basalt_worker.adapters.horde_client import HordeError
from basalt_worker.core.chat_jobs import assemble_message, build_chat_request, coerce_json_content
from basalt_worker.core.enforce import enforce_schema, enforce_tool_choice, response_format_kind
from basalt_worker.core.faults import FaultReason, fault_body
from basalt_worker.engine import capabilities
from basalt_worker.engine.events import JobEvent, LogEvent
from basalt_worker.engine.jobs_types import JobContext, Outcome
from basalt_worker.engine.submit import SUBMIT_ATTEMPTS, submit_with_retry

PROGRESS_INTERVAL_S = 0.5  # the pacer: at most ~2 progress posts per second
_MESSAGES_TIMEOUT_S = 30.0  # the horde signs a messages_url for 120 s; one GET must not hang the runner
_MAX_MESSAGES_BYTES = 36 * 1024 * 1024  # horde cap for a fetched messages_url body
_CANCEL_SUBMIT_BUDGET_S = 5.0  # best-effort fault submit while the task is being cancelled

_clock = time.monotonic  # module indirection so tests drive the pacer and the deadlines


async def fetch_messages(url: str) -> list[dict[str, Any]]:
    """GET a signed ``messages_url`` (vision jobs carry their image messages there).

    Follows redirects (requests parity) with a 30 s timeout; the body must not exceed
    36 MiB — the download stops as soon as it does, instead of buffering whatever
    arrives first — and must decode to a JSON list. Otherwise ``ValueError`` (HTTP
    failures raise ``httpx.HTTPStatusError``); the caller faults the job as ``generation_error``.
    """
    body = bytearray()
    async with (
        httpx.AsyncClient(timeout=_MESSAGES_TIMEOUT_S, follow_redirects=True) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > _MAX_MESSAGES_BYTES:
                raise ValueError("messages_url body exceeds the 36 MiB limit")
    messages = json.loads(body)
    if not isinstance(messages, list):
        raise ValueError("messages_url did not contain a messages array")
    return messages


def classify_fault(error: BasaltError) -> FaultReason:
    """Map a Basalt stream failure onto the horde fault reason.

    ``overflow`` and ``grammar`` are request-caused (the client's prompt or grammar is
    unbuildable); every other engine failure is the worker's ``generation_error``.
    """
    if error.kind == "overflow":
        return FaultReason.PROMPT_OVERFLOW
    if error.kind == "grammar":
        return FaultReason.UNBUILDABLE_GRAMMAR
    return FaultReason.GENERATION_ERROR


async def run_chat_job(ctx: JobContext) -> Outcome:
    """Run one horde chat job: fetch messages, stream, enforce, submit — or fault with the right reason.

    Cancelling the runner task faults the job best-effort (5 s budget, nothing may escape)
    and re-raises, so the supervisor's shutdown stays in charge.
    """
    started = _clock()
    try:
        return await _run_chat(ctx, started)
    except asyncio.CancelledError:
        await _fault_after_cancel(ctx, started)
        raise
    except Exception as exc:
        # A popped job must never be left unanswered (the horde auto-maintains a worker that drops
        # 20 jobs an hour), so it is faulted first; the error itself still surfaces through the pool.
        await _fault(
            ctx,
            FaultReason.GENERATION_ERROR,
            f"internal error: {type(exc).__name__}",
            usage={},
            progress_posts=0,
            started=started,
        )
        raise


async def _run_chat(ctx: JobContext, started: float) -> Outcome:
    """The chat-job flow proper (``run_chat_job`` wraps it for cancellation handling)."""
    payload = ctx.pop.get("payload") or {}
    caps = capabilities.CAPABILITIES
    messages: list[dict[str, Any]] | None = None
    if payload.get("messages_url") and not payload.get("messages"):
        try:
            messages = await fetch_messages(str(payload["messages_url"]))
        except Exception as exc:
            await _log(ctx, "warning", f"messages_url fetch failed ({type(exc).__name__})")
            return await _fault(
                ctx,
                FaultReason.GENERATION_ERROR,
                "messages_url could not be fetched",
                usage={},
                started=started,
                progress_posts=0,
            )
    build = build_chat_request(
        payload, engine_model=ctx.engine_model, vision=caps.vision, max_length_cap=caps.max_length, messages=messages
    )
    await ctx.bus.publish(
        JobEvent(
            kind="started",
            job_id=ctx.job_id,
            job_kind="chat",
            model=ctx.model,
            detail=f"{build.request['max_tokens']} tokens, stream={build.client_streams}",
        )
    )
    gen = await _stream(ctx, payload, build.request, post_progress=build.client_streams, started=started)
    if not isinstance(gen, dict):  # the stream already faulted the job
        return gen
    if gen["cancelled"]:
        return await _finish(
            ctx,
            Outcome(
                "cancelled",
                detail="cancelled by the client via progress",
                progress_posts=gen["progress_posts"],
                duration_s=_clock() - started,
            ),
        )

    message = gen["message"]
    if _is_empty_reply(message):
        if ctx.settings.worker.auto_think_off and not payload.get("reasoning_effort"):
            await _log(ctx, "warning", "reasoning-only reply; retrying once with reasoning_effort=none")
            retry = await _stream(
                ctx,
                payload,
                {**build.request, "reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}},
                post_progress=False,
                started=started,
            )
            if isinstance(retry, dict) and not _is_empty_reply(retry["message"]):
                retry["progress_posts"] = gen["progress_posts"]
                gen = retry
        message = gen["message"]
        if _is_empty_reply(message):
            if message.get("reasoning_content"):
                # every token went into thinking; submit the empty answer rather than fault
                message = {**message, "content": ""}
            else:
                return await _fault(
                    ctx,
                    FaultReason.GENERATION_ERROR,
                    "empty reply",
                    usage=gen["usage"],
                    started=started,
                    progress_posts=gen["progress_posts"],
                )

    if response_format_kind(payload) in ("json_object", "json_schema"):
        content = message.get("content") or ""
        if content.strip() or not message.get("tool_calls"):
            coerced = coerce_json_content(content)
            parsed: Any = None
            if coerced is not None:
                with suppress(ValueError, TypeError):
                    parsed = json.loads(coerced)
            if parsed is None:
                return await _fault(
                    ctx,
                    FaultReason.REPLY_REFUSED,
                    "reply is not valid JSON",
                    usage=gen["usage"],
                    started=started,
                    progress_posts=gen["progress_posts"],
                )
            if not isinstance(parsed, dict):
                # json_object and non-strict json_schema require an object at the root
                return await _fault(
                    ctx,
                    FaultReason.REPLY_REFUSED,
                    "reply is not a JSON object",
                    usage=gen["usage"],
                    started=started,
                    progress_posts=gen["progress_posts"],
                )
            if coerced != content:
                await _log(ctx, "info", "coerced response_format reply to valid JSON")
                message = {**message, "content": coerced}

    violation = enforce_tool_choice(payload, message)
    if violation is not None:
        return await _fault(
            ctx,
            FaultReason.TOOL_VIOLATION,
            violation,
            usage=gen["usage"],
            started=started,
            progress_posts=gen["progress_posts"],
        )
    errors = enforce_schema(payload, message)
    if errors:
        return await _fault(
            ctx,
            FaultReason.REPLY_REFUSED,
            errors[0],
            usage=gen["usage"],
            started=started,
            progress_posts=gen["progress_posts"],
        )

    finish = str(gen["finish_reason"])
    usage = gen["usage"]
    body: dict[str, Any] = {
        "id": ctx.job_id,
        "model_id": ctx.model,
        "message": message,
        "finish_reason": finish,
        "native_finish_reason": str(finish),
    }
    for token_key in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
        if usage.get(token_key) is not None:
            body[token_key] = usage[token_key]
    try:
        reward = await submit_with_retry(ctx.horde, body, deadline=ctx.deadline, on_retry=_retry_logger(ctx))
    except HordeError as exc:
        if exc.rc == "ChatSubmitNonconformant":
            return await _fault(
                ctx,
                FaultReason.REPLY_REFUSED,
                f"submit refused as nonconformant ({exc.status} {exc.rc})",
                usage=usage,
                started=started,
                progress_posts=gen["progress_posts"],
            )
        return await _fault(
            ctx,
            FaultReason.GENERATION_ERROR,
            f"submit failed (status {exc.status}, rc {exc.rc})",
            usage=usage,
            started=started,
            progress_posts=gen["progress_posts"],
        )
    if reward is None:
        return await _finish(
            ctx,
            Outcome(
                "abandoned",
                detail="job went stale before submit",
                usage=usage,
                progress_posts=gen["progress_posts"],
                duration_s=_clock() - started,
            ),
        )
    await _log(ctx, "info", f"submitted generation {ctx.job_id} (kudos {reward})")
    return await _finish(
        ctx,
        Outcome(
            "submitted",
            submit_body=body,
            reward=reward,
            detail=f"submitted {ctx.job_id} (kudos {reward})",
            usage=usage,
            duration_s=_clock() - started,
            progress_posts=gen["progress_posts"],
        ),
    )


async def _stream(
    ctx: JobContext, payload: dict[str, Any], request: dict[str, Any], *, post_progress: bool, started: float
) -> dict[str, Any] | Outcome:
    """Stream one chat completion and forward the deltas while generating.

    ``post_progress`` is the payload's own ``stream_progress`` (the horde carries that flag
    inside the payload only — "true when the client streams the reply, so the worker may post
    content deltas … while it generates"); nothing at the top level of a popped job says it.
    Returns the generation dict (``cancelled`` / ``message`` / ``finish_reason`` / ``usage`` /
    ``chunks`` / ``progress_posts``), or the faulted :class:`Outcome` when the engine failed or
    the deadline had already passed — the fault has been submitted and published in that case.
    The bridge never trusts the backend to stop at ``max_tokens`` (some ignore it outright), so
    the stream is cut at ``max_tokens`` plus a 25% grace — never while a tool call is being
    assembled — and a cut reply is reported as ``finish_reason: "length"``. The cut also keeps
    a runaway generation inside the horde's lease.
    """
    if _clock() >= ctx.deadline:
        return await _fault(
            ctx,
            FaultReason.GENERATION_ERROR,
            "deadline passed before generation started",
            usage={},
            started=started,
            progress_posts=0,
        )
    cap = request["max_tokens"] + max(16, request["max_tokens"] // 4)
    cancel = asyncio.Event()
    count = 0  # deltas carrying content or reasoning (~1 token each)
    tool_active = False
    seq = 0
    progress_on = post_progress
    cancelled = False
    progress_posts = 0
    pending_content = ""
    pending_reasoning = ""
    last_post = _clock()
    usage: dict[str, Any] = {}

    async def post_delta() -> None:
        """Post the pending window to the progress endpoint and resync or stop on the answer.

        ``delta.content`` is a required horde-side property — an empty string is fine, dropping
        the key makes the whole thinking phase 400. Every status is handled locally; only a
        transport failure raises, and that must not kill the generation.
        """
        nonlocal seq, progress_on, cancelled, progress_posts, pending_content, pending_reasoning, last_post
        delta: dict[str, Any] = {"content": pending_content}
        if pending_reasoning:
            delta["reasoning_content"] = pending_reasoning
        try:
            ack = await ctx.horde.progress(ctx.job_id, seq + 1, delta)
        except HordeError as exc:
            # The window is kept and rides along with the next post, so the client's stream has no gap.
            await _log(
                ctx, "warning", f"progress post failed ({exc.status} {exc.rc or 'unreachable'}); continuing generation"
            )
            last_post = _clock()
            return
        else:
            if ack.status == 200:
                seq = ack.accepted_seq if isinstance(ack.accepted_seq, int) else seq + 1
                if ack.cancelled:
                    cancelled = True
                    cancel.set()
                progress_posts += 1
            elif ack.status == 409:
                # the horde names the seq it accepts next; 0 is a real answer, so no ``or`` default here
                expected = ack.expected_seq if isinstance(ack.expected_seq, int) else seq + 1
                seq = expected - 1
                await _log(ctx, "warning", f"progress out of sequence (the horde expects {expected}); resyncing")
            elif ack.status in (404, 413):
                await _log(ctx, "warning", "the horde no longer takes progress for this job; finishing quietly")
                progress_on = False
            else:
                await _log(ctx, "warning", f"progress post answered {ack.status}")
        pending_content = ""
        pending_reasoning = ""
        last_post = _clock()

    async def on_chunk(chunk: dict[str, Any]) -> None:
        """Accumulate one parsed SSE frame and pace the progress posts (~2 per second)."""
        nonlocal count, tool_active, usage, pending_content, pending_reasoning
        delta = ((chunk.get("choices") or [{}])[0]).get("delta") or {}
        piece = delta.get("content") or ""
        rpiece = delta.get("reasoning_content") or delta.get("reasoning") or ""
        if piece:
            pending_content += piece
        if rpiece:
            pending_reasoning += rpiece
        if delta.get("tool_calls"):
            tool_active = True
        if piece or rpiece:
            count += 1
        if chunk.get("usage"):
            usage = dict(chunk["usage"])
        if progress_on and (pending_content or pending_reasoning) and _clock() - last_post > PROGRESS_INTERVAL_S:
            await post_delta()

    def stop_when(chunks: list[dict[str, Any]]) -> bool:
        """Cut the stream at the deadline or the token cap (never mid tool call)."""
        return _clock() >= ctx.deadline or (count >= cap and not tool_active)

    result = await ctx.basalt.chat_stream(
        request, request_id=ctx.job_id, cancel=cancel, stop_when=stop_when, on_chunk=on_chunk
    )
    if result.error is not None:
        error = result.error
        return await _fault(
            ctx,
            classify_fault(error),
            f"{error.kind} (status {error.status})",
            usage=usage,
            started=started,
            progress_posts=progress_posts,
        )
    if progress_on and not cancelled and (pending_content or pending_reasoning):
        await post_delta()  # flush the last window
    if cancelled:
        return {"cancelled": True, "progress_posts": progress_posts}
    assembled = assemble_message(result.chunks, parallel_tool_calls=payload.get("parallel_tool_calls"))
    # A stopped stream means the client stopped reading (cap or deadline) — a cut reply is always "length".
    finish = "length" if result.stopped else assembled.finish_reason
    return {
        "cancelled": False,
        "message": assembled.message,
        "finish_reason": finish,
        "usage": assembled.usage,
        "chunks": assembled.chunks,
        "progress_posts": progress_posts,
    }


async def _fault(
    ctx: JobContext,
    reason: FaultReason,
    detail: str,
    *,
    usage: dict[str, Any],
    progress_posts: int,
    started: float,
) -> Outcome:
    """Submit the fault body (a HordeError is logged and ignored), publish the faulted event, return the Outcome."""
    body = fault_body(ctx.job_id, reason)
    try:
        await submit_with_retry(ctx.horde, body, on_retry=_retry_logger(ctx))
    except HordeError as exc:
        await _log(ctx, "warning", f"fault submit for {ctx.job_id} failed ({exc.status} {exc.rc}); ignored")
    outcome = Outcome(
        "faulted",
        submit_body=body,
        fault_reason=reason,
        detail=detail,
        usage=usage,
        progress_posts=progress_posts,
        duration_s=_clock() - started,
    )
    return await _finish(ctx, outcome)


async def _fault_after_cancel(ctx: JobContext, started: float) -> None:
    """Best-effort fault submission when the runner task is cancelled; never raises.

    ``shield`` keeps the submit alive for up to five seconds while the task unwinds; any
    outcome — success, HordeError, timeout or a second cancellation — is swallowed.
    """
    body = fault_body(ctx.job_id, FaultReason.GENERATION_ERROR)
    outcome = Outcome(
        "faulted",
        submit_body=body,
        fault_reason=FaultReason.GENERATION_ERROR,
        detail="cancelled while generating; faulted",
        duration_s=_clock() - started,
    )
    await ctx.bus.publish(
        JobEvent(
            kind="faulted", job_id=ctx.job_id, job_kind="chat", model=ctx.model, detail=outcome.detail, outcome=outcome
        )
    )

    async def _submit() -> None:
        try:
            await ctx.horde.submit(body)
        except HordeError as exc:
            await _log(ctx, "warning", f"fault submit after cancellation failed ({exc.status} {exc.rc})")

    with suppress(BaseException):
        await asyncio.wait_for(asyncio.shield(_submit()), _CANCEL_SUBMIT_BUDGET_S)


async def _finish(ctx: JobContext, outcome: Outcome) -> Outcome:
    """Publish the terminal JobEvent for ``outcome`` and return it (every terminal path goes through here)."""
    await ctx.bus.publish(
        JobEvent(
            kind=outcome.state,
            job_id=ctx.job_id,
            job_kind="chat",
            model=ctx.model,
            detail=outcome.detail,
            kudos=outcome.reward,
            outcome=outcome,
        )
    )
    return outcome


async def _log(ctx: JobContext, level: str, message: str) -> None:
    """Publish a LogEvent on the job's bus (metadata only — never prompt or reply text, G11)."""
    await ctx.bus.publish(LogEvent(level=level, message=message))


def _retry_logger(ctx: JobContext) -> Callable[[HordeError, int, float], Awaitable[None]]:
    """The ``on_retry`` hook for one job's submissions: a warning on the job's bus before each sleep.

    The message carries ids and status metadata only — never prompt or reply text (G11).
    """

    async def on_retry(error: HordeError, attempt: int, delay: float) -> None:
        await _log(
            ctx,
            "warning",
            f"job {ctx.job_id}: submit refused (status {error.status}, rc {error.rc}); "
            f"retrying in {delay:g} s (attempt {attempt}/{SUBMIT_ATTEMPTS})",
        )

    return on_retry


def _is_empty_reply(message: dict[str, Any]) -> bool:
    """True when the reply has neither text content (whitespace-only counts as empty) nor tool calls."""
    return not (message.get("content") or "").strip() and not message.get("tool_calls")
