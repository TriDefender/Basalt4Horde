"""The bridge's own chat guarantees: `tool_choice_enforced` and `structured_output_enforced`.

The horde routes a job to a worker on trust alone, so the bridge enforces the two
guarantees itself before submitting (plan §1.2.1 F8 decides the fault reason; the
caller maps a violation to it). Both functions take the raw horde payload and the
assembled reply message and are pure.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from basalt_worker.core.schema_validate import validate_schema


def response_format_kind(payload: Mapping[str, Any]) -> str | None:
    """The response_format type a chat payload asks for: "json_object", "json_schema" or None."""
    rf = payload.get("response_format")
    if isinstance(rf, Mapping) and rf.get("type") in ("json_object", "json_schema"):
        return str(rf["type"])
    return None


def enforce_tool_choice(payload: Mapping[str, Any], message: Mapping[str, Any]) -> str | None:
    """`tool_choice_enforced`: a required or named choice really produces that call.

    Returns None when the reply honours `tool_choice`, else a human-readable
    violation. The backend constrains the reply with a grammar, so a violation
    means the backend ignored the choice and the client would get text where it
    asked for a call.
    """
    choice = payload.get("tool_choice")
    if choice is None or choice in ("auto", "none"):
        return None
    want: str | None = None
    if choice == "required":
        want = "*"
    elif isinstance(choice, Mapping):
        fn = choice.get("function")
        name = (fn.get("name") if isinstance(fn, Mapping) else None) or choice.get("name")
        if isinstance(name, str) and name:
            space = choice.get("namespace")
            want = f"{space}.{name}" if isinstance(space, str) and space else name
    if want is None:
        return None
    calls: list[Any] = []
    for c in message.get("tool_calls") or []:
        fn = c.get("function") if isinstance(c, Mapping) else None
        calls.append(fn.get("name") if isinstance(fn, Mapping) else None)
    if want == "*" and calls:
        return None
    if want != "*" and want in calls:
        return None
    return f"tool_choice {choice!r} was not honoured (tool calls: {calls})"


def enforce_schema(payload: Mapping[str, Any], message: Mapping[str, Any]) -> list[str]:
    """`structured_output_enforced`: a strict json_schema reply validates against it.

    Returns [] when fine, else the validation errors. Only strict schemas are
    checked — that is the guarantee the horde declares; a reply with tool_calls is
    the other allowed answer (tools + format) and passes.
    """
    rf = payload.get("response_format")
    if not (isinstance(rf, Mapping) and rf.get("type") == "json_schema"):
        return []
    spec = rf.get("json_schema")
    if not isinstance(spec, Mapping) or spec.get("strict") is not True:
        return []
    schema = spec.get("schema")
    if not isinstance(schema, Mapping):
        return []
    if message.get("tool_calls"):
        return []
    try:
        parsed = json.loads(message.get("content") or "")
    except (ValueError, TypeError):
        return ["content is not valid JSON"]
    return validate_schema(parsed, schema)
