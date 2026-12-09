"""The five horde fault reasons and the faulted submit body (plan §3.5)."""

from basalt_worker.core.faults import REQUEST_CAUSED, FaultReason, fault_body


def test_five_members() -> None:
    assert {reason.value for reason in FaultReason} == {
        "prompt_overflow",
        "unbuildable_grammar",
        "tool_violation",
        "reply_refused",
        "generation_error",
    }


def test_request_caused_partition() -> None:
    expected = {FaultReason.PROMPT_OVERFLOW, FaultReason.UNBUILDABLE_GRAMMAR, FaultReason.TOOL_VIOLATION}
    assert expected == REQUEST_CAUSED
    worker_caused = set(FaultReason) - REQUEST_CAUSED
    assert worker_caused == {FaultReason.REPLY_REFUSED, FaultReason.GENERATION_ERROR}


def test_fault_body_shape() -> None:
    assert fault_body("job-1") == {"id": "job-1", "state": "faulted", "generation": "faulted", "seed": -1}
    body = fault_body("job-2", FaultReason.PROMPT_OVERFLOW)
    assert body["fault_reason"] == "prompt_overflow"
    assert body["id"] == "job-2" and body["state"] == "faulted" and body["seed"] == -1
