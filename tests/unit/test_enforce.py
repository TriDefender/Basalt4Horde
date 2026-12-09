"""The bridge's own chat guarantees: tool_choice and strict json_schema enforcement."""

from typing import Any

from basalt_worker.core.enforce import enforce_schema, enforce_tool_choice, response_format_kind


def message(content: Any = None, **extra: Any) -> dict[str, Any]:
    return {"role": "assistant", "content": content, **extra}


def call(name: str, arguments: str = "{}") -> dict[str, Any]:
    return {"id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments}}


# ---- enforce_tool_choice ---------------------------------------------------


def test_tool_choice_absent_auto_none_are_ok() -> None:
    assert enforce_tool_choice({}, message("hi")) is None
    assert enforce_tool_choice({"tool_choice": None}, message("hi")) is None
    assert enforce_tool_choice({"tool_choice": "auto"}, message("hi")) is None
    assert enforce_tool_choice({"tool_choice": "none"}, message("hi")) is None


def test_required_with_and_without_calls() -> None:
    payload = {"tool_choice": "required"}
    assert enforce_tool_choice(payload, message("hi", tool_calls=[call("f")])) is None
    assert enforce_tool_choice(payload, message("just text")) is not None
    assert enforce_tool_choice(payload, message()) is not None  # no content, no calls


def test_named_function_choice_matches_call_name() -> None:
    payload = {"tool_choice": {"function": {"name": "get_weather"}}}
    assert enforce_tool_choice(payload, message(tool_calls=[call("get_weather")])) is None
    assert enforce_tool_choice(payload, message(tool_calls=[call("other")])) is not None
    violation = enforce_tool_choice(payload, message("text"))
    assert "get_weather" in violation and "tool_choice" in violation


def test_named_choice_with_shorthand_name_key() -> None:
    payload = {"tool_choice": {"name": "get_weather"}}
    assert enforce_tool_choice(payload, message(tool_calls=[call("get_weather")])) is None
    assert enforce_tool_choice(payload, message(tool_calls=[call("other")])) is not None


def test_named_choice_with_namespace() -> None:
    payload = {"tool_choice": {"name": "get_weather", "namespace": "weather"}}
    assert enforce_tool_choice(payload, message(tool_calls=[call("weather.get_weather")])) is None
    assert enforce_tool_choice(payload, message(tool_calls=[call("get_weather")])) is not None
    assert enforce_tool_choice(payload, message(tool_calls=[call("other.get_weather")])) is not None


def test_choice_without_a_usable_name_is_ok() -> None:
    assert enforce_tool_choice({"tool_choice": {"format": "odd"}}, message("text")) is None
    assert (
        enforce_tool_choice(
            {
                "tool_choice": {"function": {}},
            },
            message("text"),
        )
        is None
    )
    assert (
        enforce_tool_choice(
            {
                "tool_choice": {"name": ""},
            },
            message("text"),
        )
        is None
    )


def test_message_without_tool_calls_key_is_safe() -> None:
    payload = {"tool_choice": "required"}
    assert enforce_tool_choice(payload, message()) is not None
    assert enforce_tool_choice(payload, message(tool_calls=[])) is not None


# ---- response_format_kind --------------------------------------------------


def test_response_format_kinds() -> None:
    assert response_format_kind({"response_format": {"type": "json_object"}}) == "json_object"
    assert response_format_kind({"response_format": {"type": "json_schema"}}) == "json_schema"
    assert response_format_kind({"response_format": {"type": "text"}}) is None
    assert response_format_kind({}) is None
    assert response_format_kind({"response_format": "json_object"}) is None


# ---- enforce_schema --------------------------------------------------------

STRICT = {"type": "json_schema", "json_schema": {"strict": True, "schema": {"type": "object"}}}


def test_strict_schema_passing_and_failing_reply() -> None:
    payload = {"response_format": STRICT}
    assert enforce_schema(payload, message('{"a": 1}')) == []
    errors = enforce_schema(payload, message("[1, 2]"))
    assert errors == ["$: expected object, got list"]


def test_strict_schema_validates_nested_content() -> None:
    payload = {
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "strict": True,
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
            },
        }
    }
    assert enforce_schema(payload, message('{"n": 5}')) == []
    assert enforce_schema(payload, message('{"n": "5"}')) == ["$.n: expected integer, got str"]
    assert enforce_schema(payload, message("{}")) == ["$: missing required property 'n'"]


def test_non_strict_json_schema_is_skipped() -> None:
    payload = {
        "response_format": {"type": "json_schema", "json_schema": {"strict": False, "schema": {"type": "object"}}}
    }
    assert enforce_schema(payload, message("not json")) == []
    strict_missing = {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}}
    assert enforce_schema({"response_format": strict_missing}, message("not json")) == []


def test_json_object_and_other_formats_are_not_schema_checked() -> None:
    assert enforce_schema({"response_format": {"type": "json_object"}}, message("not json")) == []
    assert enforce_schema({}, message("not json")) == []


def test_tool_call_reply_passes_strict_schema() -> None:
    payload = {"response_format": STRICT}
    assert enforce_schema(payload, message(tool_calls=[call("f")])) == []


def test_invalid_json_content_is_reported() -> None:
    assert enforce_schema({"response_format": STRICT}, message("no json here")) == ["content is not valid JSON"]
    assert enforce_schema({"response_format": STRICT}, message()) == ["content is not valid JSON"]


def test_missing_or_ill_shaped_schema_is_skipped() -> None:
    assert enforce_schema({"response_format": {"type": "json_schema"}}, message("not json")) == []
    assert (
        enforce_schema(
            {"response_format": {"type": "json_schema", "json_schema": {"strict": True, "schema": "nope"}}},
            message("not json"),
        )
        == []
    )
