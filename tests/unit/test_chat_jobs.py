"""Chat-job mapping: request build, JSON salvage, finish mapping and stream assembly."""

from typing import Any

from basalt_worker.core.chat_jobs import (
    EFFORT_MAP,
    STOP_LIMIT,
    VALID_FINISH,
    assemble_message,
    build_chat_request,
    coerce_json_content,
    map_finish_reason,
    strip_images,
)

CAP = 2048


def build(payload: dict[str, Any], **kw: Any) -> Any:
    kw.setdefault("engine_model", "qwen")
    kw.setdefault("vision", True)
    kw.setdefault("max_length_cap", CAP)
    return build_chat_request(payload, **kw)


def delta(content: str | None = None, finish: str | None = None, **delta_keys: Any) -> dict[str, Any]:
    """One parsed SSE chunk; `delta_keys` are fields of the delta itself (reasoning, tool_calls)."""
    body: dict[str, Any] = dict(delta_keys)
    if content is not None:
        body["content"] = content
    choice: dict[str, Any] = {"delta": body, "index": 0}
    if finish is not None:
        choice["finish_reason"] = finish
    return {"choices": [choice]}


# ---- strip_images ----------------------------------------------------------


def test_strip_images_removes_image_part_variants() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look "},
                {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
                {"image": "data:image/png;base64,AAA"},
                {"image_url": "https://x/y.png"},
                {"type": "text", "text": "now"},
            ],
        }
    ]
    assert strip_images(messages) == [{"role": "user", "content": "look now"}]


def test_strip_images_without_images_joins_text_parts() -> None:
    messages = [{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}]
    assert strip_images(messages) == [{"role": "user", "content": "ab"}]


def test_strip_images_string_content_untouched() -> None:
    messages = [{"role": "user", "content": "plain"}, {"role": "assistant", "content": "ok"}]
    assert strip_images(messages) == messages


def test_strip_images_empty_join_becomes_none() -> None:
    only_image = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "u"}}]}]
    assert strip_images(only_image) == [{"role": "user", "content": None}]
    empty = [{"role": "user", "content": []}]
    assert strip_images(empty) == [{"role": "user", "content": None}]


def test_strip_images_preserves_other_keys() -> None:
    messages = [{"role": "user", "name": "kim", "content": [{"type": "text", "text": "hi"}]}]
    assert strip_images(messages) == [{"role": "user", "name": "kim", "content": "hi"}]


# ---- build_chat_request ----------------------------------------------------


def test_build_base_request_shape() -> None:
    payload = {"messages": [{"role": "user", "content": "hi"}], "max_length": 300}
    built = build(payload)
    assert built.request == {
        "model": "qwen",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 300,
        "stream": False,
    }
    assert built.client_streams is False
    assert built.dropped == []


def test_max_tokens_clamps_low_and_high() -> None:
    assert build({"max_length": 1}, max_length_cap=1).request["max_tokens"] == 1
    assert build({"max_length": 15}).request["max_tokens"] == 15
    assert build({"max_length": 10_000}).request["max_tokens"] == CAP
    assert build({"max_length": 300}).request["max_tokens"] == 300


def test_max_tokens_none_and_invalid_mean_512() -> None:
    assert build({}).request["max_tokens"] == 512
    assert build({"max_length": None}).request["max_tokens"] == 512
    assert build({"max_length": "abc"}).request["max_tokens"] == 512
    assert build({"max_length": 0}).request["max_tokens"] == 512
    assert build({"max_length": True}).request["max_tokens"] == 512
    assert build({}, max_length_cap=128).request["max_tokens"] == 128  # the default is capped too


def test_stream_flag_follows_stream_progress() -> None:
    assert build({"stream_progress": True}).client_streams is True
    assert build({"stream_progress": True}).request["stream"] is True
    assert build({"stream_progress": False}).request["stream"] is False
    assert build({}).request["stream"] is False


def test_sampling_parameters_forwarded_with_negatives() -> None:
    payload = {"temperature": 1.5, "top_p": 0.2, "frequency_penalty": -0.5, "presence_penalty": 0.7}
    req = build(payload).request
    assert req["temperature"] == 1.5
    assert req["top_p"] == 0.2
    assert req["frequency_penalty"] == -0.5
    assert req["presence_penalty"] == 0.7
    sample_keys = {"temperature", "top_p", "frequency_penalty", "presence_penalty"}
    assert build({}).request.keys() & sample_keys == set()


def test_an_out_of_range_sampling_value_is_clipped_and_a_non_number_is_dropped() -> None:
    """A negative temperature becomes 0. A word is not a number, so it cannot be clipped."""
    built = build({"temperature": -1, "top_p": 1.5, "frequency_penalty": "nope"})
    assert built.request["temperature"] == 0
    assert built.request["top_p"] == 1
    assert "frequency_penalty" not in built.request
    assert any(note.startswith("temperature=-1 clamped to 0") for note in built.dropped)


def test_stop_sequence_filters_empty_and_cuts_at_four() -> None:
    stops = ["a", "", "b", "c", "d", "e", ""]
    built = build({"stop_sequence": stops})
    assert built.request["stop"] == ["a", "b", "c", "d"]
    assert built.dropped == ["e"]
    assert STOP_LIMIT == 4
    assert build({"stop_sequence": ["a", "b"]}).dropped == []
    assert "stop" not in build({"stop_sequence": []}).request
    assert "stop" not in build({}).request


def test_seed_forwarded_only_when_truthy() -> None:
    assert build({"seed": 42}).request["seed"] == 42
    assert "seed" not in build({"seed": 0}).request
    assert "seed" not in build({}).request


def test_effort_mapping_and_enable_thinking_only_for_none() -> None:
    assert EFFORT_MAP == {"minimal": "low", "xhigh": "max"}
    assert build({"reasoning_effort": "minimal"}).request["reasoning_effort"] == "low"
    assert build({"reasoning_effort": "low"}).request["reasoning_effort"] == "low"
    assert build({"reasoning_effort": "medium"}).request["reasoning_effort"] == "medium"
    assert build({"reasoning_effort": "high"}).request["reasoning_effort"] == "high"
    assert build({"reasoning_effort": "xhigh"}).request["reasoning_effort"] == "max"
    assert "chat_template_kwargs" not in build({"reasoning_effort": "high"}).request
    effort_none = build({"reasoning_effort": "none"}).request
    assert effort_none["reasoning_effort"] == "none"
    assert effort_none["chat_template_kwargs"] == {"enable_thinking": False}
    assert "chat_template_kwargs" not in build({"reasoning_effort": "weird"}).request
    assert "reasoning_effort" not in build({}).request


def test_tools_tool_choice_and_parallel_only_with_tools() -> None:
    tools = [{"type": "function", "function": {"name": "f"}}]
    built = build({"tools": tools, "tool_choice": "auto", "parallel_tool_calls": False})
    assert built.request["tools"] == tools
    assert built.request["tool_choice"] == "auto"
    assert built.request["parallel_tool_calls"] is False
    assert "tool_choice" not in build({"tools": tools}).request
    assert "parallel_tool_calls" not in build({"tools": tools}).request
    assert "tools" not in build({"tool_choice": "required", "parallel_tool_calls": True}).request


def test_response_format_passthrough() -> None:
    rf = {"type": "json_schema", "json_schema": {"strict": True, "schema": {"type": "object"}}}
    assert build({"response_format": rf}).request["response_format"] == rf
    assert "response_format" not in build({}).request


def test_messages_argument_beats_payload() -> None:
    fetched = [{"role": "user", "content": "fetched"}]
    built = build({"messages": [{"role": "user", "content": "payload"}]}, messages=fetched)
    assert built.request["messages"] == fetched


def test_messages_fall_back_to_payload_then_empty() -> None:
    payload_messages = [{"role": "user", "content": "payload"}]
    assert build({"messages": payload_messages}).request["messages"] == payload_messages
    assert build({}).request["messages"] == []


def test_vision_false_strips_images_from_messages() -> None:
    payload_messages = [{"role": "user", "content": [{"type": "image_url", "image_url": "u"}, {"text": "hi"}]}]
    stripped = build({"messages": payload_messages}, vision=False).request["messages"]
    assert stripped == [{"role": "user", "content": "hi"}]
    kept = build({"messages": payload_messages}, vision=True).request["messages"]
    assert kept == payload_messages


def test_vision_false_strips_the_fetched_messages_override() -> None:
    fetched = [{"role": "user", "content": [{"type": "text", "text": "a"}, {"image": "x"}]}]
    assert build({}, vision=False, messages=fetched).request["messages"] == [{"role": "user", "content": "a"}]


# ---- coerce_json_content ---------------------------------------------------


def test_coerce_plain_object_and_array_pass_through() -> None:
    assert coerce_json_content('{"a": 1}') == '{"a": 1}'
    assert coerce_json_content('  {"a": 1}  ') == '{"a": 1}'
    assert coerce_json_content("[1, 2]") == "[1, 2]"


def test_coerce_fenced_block() -> None:
    assert coerce_json_content('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert coerce_json_content('```\n{"a": 1}\n```') == '{"a": 1}'
    assert coerce_json_content('Here:\n```JSON\n{"a": 1}\n```\ndone') == '{"a": 1}'


def test_coerce_preamble_with_object() -> None:
    assert coerce_json_content('The answer is {"a": {"b": 2}} as requested') == '{"a": {"b": 2}}'


def test_coerce_nested_braces_and_array_span() -> None:
    assert coerce_json_content('prefix {"a": [{"b": 1}]} suffix') == '{"a": [{"b": 1}]}'
    assert coerce_json_content("list: [1, 2, 3] end") == "[1, 2, 3]"
    # an object span is tried before an array span, so braces win here (legacy order)
    assert coerce_json_content('list: [1, {"x": [2]}] end') == '{"x": [2]}'


def test_coerce_prose_and_empty_return_none() -> None:
    assert coerce_json_content("no json at all") is None
    assert coerce_json_content("") is None
    assert coerce_json_content('{"broken": ') is None  # braces exist but never parse


def test_coerce_fenced_preferred_then_raw_span() -> None:
    text = 'x {"outer": 1} ```json\n{"fenced": 2}\n```'
    assert coerce_json_content(text) == '{"fenced": 2}'


# ---- map_finish_reason -----------------------------------------------------


def test_map_finish_reason_valid_values_pass_through() -> None:
    for reason in VALID_FINISH:
        assert map_finish_reason(reason, False) == reason
    assert VALID_FINISH == ("stop", "length", "content_filter", "tool_calls")


def test_map_finish_reason_tool_calls_override_except_length() -> None:
    assert map_finish_reason("stop", True) == "tool_calls"
    assert map_finish_reason(None, True) == "tool_calls"
    assert map_finish_reason("weird", True) == "tool_calls"
    assert map_finish_reason("length", True) == "length"


def test_map_finish_reason_unknown_becomes_stop() -> None:
    assert map_finish_reason(None, False) == "stop"
    assert map_finish_reason("max_tokens", False) == "stop"
    assert map_finish_reason("", False) == "stop"


# ---- assemble_message ------------------------------------------------------


def test_assemble_content_splits_over_deltas() -> None:
    out = assemble_message([delta("Hel"), delta("lo"), delta(finish="stop")])
    assert out.message == {"role": "assistant", "content": "Hello"}
    assert out.finish_reason == "stop"
    assert out.chunks == 2
    assert out.usage == {}


def test_assemble_reasoning_via_both_keys() -> None:
    chunks = [delta(reasoning_content="thin"), delta(reasoning="king"), delta("answer")]
    out = assemble_message(chunks)
    assert out.message == {"role": "assistant", "content": "answer", "reasoning_content": "thinking"}
    assert out.chunks == 3


def test_assemble_empty_stream_yields_null_content() -> None:
    out = assemble_message([])
    assert out.message == {"role": "assistant", "content": None}
    assert out.finish_reason == "stop"
    assert out.chunks == 0
    assert "reasoning_content" not in out.message
    assert "tool_calls" not in out.message


def _tc(index: int, **frag: Any) -> dict[str, Any]:
    return {"index": index, **frag}


def test_assemble_tool_call_fragments_by_index() -> None:
    chunks = [
        delta(tool_calls=[_tc(0, id="call_a", function={"name": "get", "arguments": '{"x"'})]),
        delta(tool_calls=[_tc(0, function={"arguments": ": 1}"})]),
        delta(finish="tool_calls"),
    ]
    out = assemble_message(chunks)
    assert out.message["tool_calls"] == [
        {"id": "call_a", "type": "function", "function": {"name": "get", "arguments": '{"x": 1}'}}
    ]
    assert out.finish_reason == "tool_calls"
    assert out.chunks == 0  # tool-call fragments are not content chunks


def test_assemble_two_tool_calls_in_index_order() -> None:
    chunks = [
        delta(tool_calls=[_tc(0, id="a", function={"name": "first", "arguments": "{}"})]),
        delta(tool_calls=[_tc(1, id="b", function={"name": "second", "arguments": "{}"})]),
    ]
    out = assemble_message(chunks)
    assert [c["function"]["name"] for c in out.message["tool_calls"]] == ["first", "second"]
    assert out.finish_reason == "tool_calls"


def test_assemble_concatenates_id_name_and_arguments() -> None:
    chunks = [
        delta(tool_calls=[_tc(0, id="call_", function={"name": "wea", "arguments": '{"t"'})]),
        delta(tool_calls=[_tc(0, id="ther", function={"name": "ther", "arguments": ":1}"})]),
    ]
    out = assemble_message(chunks)
    single = out.message["tool_calls"][0]
    assert single["id"] == "call_ther"
    assert single["function"]["name"] == "weather"
    assert single["function"]["arguments"] == '{"t":1}'


def test_assemble_drops_slots_without_a_name() -> None:
    chunks = [
        delta(tool_calls=[_tc(0, id="a", function={"name": "real", "arguments": "{}"})]),
        delta(tool_calls=[_tc(1, function={"arguments": '{"orphan": 1}'})]),
    ]
    out = assemble_message(chunks)
    assert out.message["tool_calls"] == [
        {"id": "a", "type": "function", "function": {"name": "real", "arguments": "{}"}}
    ]


def test_assemble_all_unnamed_slots_mean_no_tool_calls() -> None:
    chunks = [delta(tool_calls=[_tc(0, function={"arguments": "{}"})]), delta(finish="tool_calls")]
    out = assemble_message(chunks)
    assert "tool_calls" not in out.message
    # the stream's own "tool_calls" is a valid reason and no call survived to override it
    assert out.finish_reason == "tool_calls"


def test_assemble_parallel_false_keeps_first_call() -> None:
    calls = [
        _tc(0, id="a", function={"name": "first", "arguments": "{}"}),
        _tc(1, id="b", function={"name": "second", "arguments": "{}"}),
    ]
    chunks = [delta(tool_calls=calls)]
    assert len(assemble_message(chunks, parallel_tool_calls=False).message["tool_calls"]) == 1
    assert len(assemble_message(chunks, parallel_tool_calls=True).message["tool_calls"]) == 2
    assert len(assemble_message(chunks).message["tool_calls"]) == 2


def test_assemble_usage_last_object_wins() -> None:
    first = {"prompt_tokens": 1, "completion_tokens": 2}
    last = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
    chunks: list[dict[str, Any]] = [{"usage": first}, delta("x"), {"usage": last}]
    assert assemble_message(chunks).usage == last
    assert assemble_message([delta("x")]).usage == {}


def test_assemble_last_finish_reason_and_content_filter_passes_through() -> None:
    chunks = [delta("a", finish="stop"), delta("b", finish="content_filter")]
    assert assemble_message(chunks).finish_reason == "content_filter"


def test_assemble_length_stays_length_with_tool_calls() -> None:
    chunks = [delta(tool_calls=[_tc(0, function={"name": "f"})]), delta(finish="length")]
    assert assemble_message(chunks).finish_reason == "length"


def test_assemble_message_shape_with_everything() -> None:
    chunks = [
        delta(reasoning="r1"),
        delta("part"),
        delta(tool_calls=[_tc(0, id="t", function={"name": "f", "arguments": "{}"})]),
        delta("ial"),
        delta(finish="tool_calls"),
        {"usage": {"completion_tokens": 9}},
    ]
    out = assemble_message(chunks)
    assert out.message == {
        "role": "assistant",
        "content": "partial",
        "reasoning_content": "r1",
        "tool_calls": [{"id": "t", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
    }
    assert out.finish_reason == "tool_calls"
    assert out.usage == {"completion_tokens": 9}
    assert out.chunks == 3  # one reasoning delta + two content deltas
