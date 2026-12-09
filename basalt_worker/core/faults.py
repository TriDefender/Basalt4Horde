"""Fault reasons a chat job may be submitted with (AI-Horde swagger: SubmitInputKobold.fault_reason)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class FaultReason(StrEnum):
    PROMPT_OVERFLOW = "prompt_overflow"  # request-caused
    UNBUILDABLE_GRAMMAR = "unbuildable_grammar"  # request-caused
    TOOL_VIOLATION = "tool_violation"  # request-caused
    REPLY_REFUSED = "reply_refused"  # worker-caused
    GENERATION_ERROR = "generation_error"  # worker-caused


REQUEST_CAUSED: frozenset[FaultReason] = frozenset(
    {FaultReason.PROMPT_OVERFLOW, FaultReason.UNBUILDABLE_GRAMMAR, FaultReason.TOOL_VIOLATION}
)


def fault_body(job_id: str, reason: FaultReason | None = None) -> dict[str, Any]:
    """The submit body that faults a job."""
    body: dict[str, Any] = {"id": job_id, "state": "faulted", "generation": "faulted", "seed": -1}
    if reason is not None:
        body["fault_reason"] = reason.value
    return body
