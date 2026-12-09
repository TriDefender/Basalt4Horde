"""Unit tests for basalt_worker.core.prompt_adapter.rewrite: the incoming-format gate, the
/apply-template messages and thinking kwargs, the probe-render marker derivation, stop
translation and continuation rewriting. Synthetic prompts only; the bundled tables come from
the package's own adapters directory."""

from dataclasses import replace

import pytest

from basalt_worker.core.prompt_adapter import load
from basalt_worker.core.prompt_adapter.rewrite import (
    PROBE_ASST,
    PROBE_USER,
    PROBE_USER2,
    ModelMarkers,
    classify_incoming,
    engine_stops,
    markers_from_renders,
    messages_for_template,
    rewrite_continuation,
    thinking_kwargs,
)

ADAPTERS = load()
ALPACA = next(table for table in ADAPTERS.candidates if table.name == "Alpaca")

CHATML_MARKERS = ModelMarkers(
    user_start="<|im_start|>user\n",
    user_end="<|im_end|>\n",
    assistant_start="<|im_start|>assistant\n",
    assistant_end="<|im_end|>\n",
)


# --------------------------------------------------------------------------- classify_incoming


class TestClassifyIncoming:
    def test_an_alpaca_prompt_ending_at_its_response_header_is_adapted(self):
        incoming = classify_incoming("### Instruction:\nSay hi\n### Response:\n", ADAPTERS.candidates)
        assert incoming.action == "adapt"
        assert incoming.source_name == "Alpaca"
        assert incoming.turns == (("user", "Say hi"), ("assistant", ""))
        assert incoming.turns[-1][0] == "assistant"
        assert incoming.reason

    def test_a_long_roleplay_quoting_both_markers_is_passthrough(self):
        prompt = (
            "The archivist unrolls the scroll and reads aloud.\n\n"
            "### Instruction:\nThe rune says the hero must go north.\n\n"
            "### Response:\n" + "The hall stayed silent. " * 200
        )
        incoming = classify_incoming(prompt, ADAPTERS.candidates)
        assert incoming.action == "passthrough"
        assert incoming.source_name == "Alpaca"
        assert incoming.turns == ()
        assert incoming.reason

    def test_a_roleplay_ending_in_a_quoted_instruction_is_passthrough(self):
        prompt = "The scroll reads:\n### Instruction:\nGo north, the rune says.\n\nAnd the hall waited."
        incoming = classify_incoming(prompt, ADAPTERS.candidates)
        assert incoming.action == "passthrough"
        assert incoming.source_name == "Alpaca"
        assert incoming.turns == ()

    def test_a_plain_prompt_is_passthrough_without_a_source(self):
        incoming = classify_incoming("Once upon a time, a dragon.", ADAPTERS.candidates)
        assert incoming.action == "passthrough"
        assert incoming.source_name is None
        assert incoming.turns == ()


# --------------------------------------------------------------------------- messages_for_template


class TestMessagesForTemplate:
    def test_turns_become_messages_in_order(self):
        turns = (("system", "You are."), ("user", "Hi"), ("assistant", "Hel"))
        assert messages_for_template(turns) == [
            {"role": "system", "content": "You are."},
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hel"},
        ]

    def test_no_empty_assistant_message_is_appended(self):
        assert messages_for_template((("user", "Hi"),)) == [{"role": "user", "content": "Hi"}]

    def test_an_empty_prefill_turn_is_kept_as_the_last_message(self):
        assert messages_for_template((("user", "Hi"), ("assistant", ""))) == [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": ""},
        ]


# --------------------------------------------------------------------------- thinking_kwargs


class TestThinkingKwargs:
    @pytest.mark.parametrize(
        ("budget", "payload", "expected"),
        [
            (0, {}, {"enable_thinking": False}),
            (None, {}, {}),
            (1234, {}, {}),
            (None, {"reasoning_effort": "high"}, {"reasoning_effort": "high"}),
            (None, {"reasoning_effort": "HIGH"}, {"reasoning_effort": "HIGH"}),
            (None, {"reasoning_effort": " none "}, {"enable_thinking": False}),
            (1234, {"reasoning_effort": "none"}, {"enable_thinking": False}),
            (0, {"reasoning_effort": "high"}, {"enable_thinking": False}),
            (None, {"reasoning_effort": ""}, {}),
            (None, {"reasoning_effort": 3}, {}),
        ],
    )
    def test_the_template_kwargs_follow_the_budget_and_the_named_effort(self, budget, payload, expected):
        assert thinking_kwargs(budget, payload) == expected


# --------------------------------------------------------------------------- markers_from_renders


def _chatml_renders() -> tuple[str, str, str]:
    user_only = f"<|im_start|>user\n{PROBE_USER}<|im_end|>\n<|im_start|>assistant\n"
    user_then_asst = (
        f"<|im_start|>user\n{PROBE_USER}<|im_end|>\n"
        f"<|im_start|>assistant\n{PROBE_ASST}<|im_end|>\n"
        "<|im_start|>assistant\n"
    )
    user_asst_user = (
        f"<|im_start|>user\n{PROBE_USER}<|im_end|>\n"
        f"<|im_start|>assistant\n{PROBE_ASST}<|im_end|>\n"
        f"<|im_start|>user\n{PROBE_USER2}<|im_end|>\n"
        "<|im_start|>assistant\n"
    )
    return user_only, user_then_asst, user_asst_user


class TestMarkersFromRenders:
    def test_chatml_renders_recover_the_markers(self):
        assert markers_from_renders(*_chatml_renders()) == CHATML_MARKERS

    def test_a_render_missing_its_probe_returns_none(self):
        user_only, user_then_asst, user_asst_user = _chatml_renders()
        assert markers_from_renders(user_only.replace(PROBE_USER, "gone"), user_then_asst, user_asst_user) is None

    def test_no_generation_opening_after_the_assistant_probe_returns_none(self):
        user_only, user_then_asst, user_asst_user = _chatml_renders()
        truncated = user_then_asst[: user_then_asst.rindex("<|im_start|>assistant\n")]
        assert markers_from_renders(user_only, truncated, user_asst_user) is None

    def test_no_marker_before_the_user_probe_returns_none(self):
        _, user_then_asst, user_asst_user = _chatml_renders()
        bare = f"{PROBE_USER}<|im_end|>\n<|im_start|>assistant\n"
        assert markers_from_renders(bare, user_then_asst, user_asst_user) is None


# --------------------------------------------------------------------------- engine_stops


class TestEngineStops:
    def test_client_role_marker_stops_are_translated_to_the_model_markers(self):
        stops, backfill = engine_stops(["### Instruction:", "### Response:"], ALPACA, CHATML_MARKERS)
        assert stops == ["<|im_start|>user\n", "<|im_start|>assistant\n"]
        assert backfill == {
            "<|im_start|>user\n": "### Instruction:",
            "<|im_start|>assistant\n": "### Response:",
        }

    def test_a_marker_stop_with_its_whitespace_translates_too(self):
        stops, backfill = engine_stops(["### Instruction:\n"], ALPACA, CHATML_MARKERS)
        assert stops == ["<|im_start|>user\n"]
        assert backfill == {"<|im_start|>user\n": "### Instruction:\n"}

    def test_the_added_next_speaker_stop_is_not_a_backfill_key(self):
        stops, backfill = engine_stops([], ALPACA, CHATML_MARKERS)
        assert stops == ["<|im_start|>user\n"]
        assert backfill == {}

    def test_stops_that_are_not_role_markers_are_kept_as_sent(self):
        stops, backfill = engine_stops(["USER:"], ALPACA, CHATML_MARKERS)
        assert stops == ["USER:", "<|im_start|>user\n"]
        assert backfill == {}

    def test_a_stop_mapping_to_an_empty_model_marker_is_dropped(self):
        markers = replace(CHATML_MARKERS, user_end="")
        stops, backfill = engine_stops(["\n\n"], ALPACA, markers)
        assert stops == ["<|im_start|>user\n"]
        assert backfill == {}


# --------------------------------------------------------------------------- rewrite_continuation


class TestRewriteContinuation:
    def test_a_leaked_model_user_marker_becomes_the_clients_marker(self):
        text = "Sure.<|im_start|>user\nWhat next?"
        assert rewrite_continuation(text, ALPACA, CHATML_MARKERS) == "Sure.### Instruction:\nWhat next?"

    def test_the_answer_is_not_wrapped_or_given_a_new_header(self):
        assert rewrite_continuation("Hi there", ALPACA, CHATML_MARKERS) == "Hi there"

    def test_the_longest_marker_wins_at_one_spot(self):
        markers = ModelMarkers(user_start="<x>", user_end="", assistant_start="<x>a", assistant_end="")
        assert rewrite_continuation("<x>a done", ALPACA, markers) == "### Response:\n done"

    def test_a_marker_the_source_does_not_have_is_left_as_the_model_wrote_it(self):
        source = replace(
            ALPACA,
            roles={**ALPACA.roles, "assistant": {"start": "", "end": ALPACA.assistant_end}},
        )
        text = "Sure.<|im_start|>assistant\nNext."
        assert rewrite_continuation(text, source, CHATML_MARKERS) == text

    def test_think_text_that_is_not_a_marker_is_kept(self):
        text = "<think>weigh the user's words</think>Fine."
        assert rewrite_continuation(text, ALPACA, CHATML_MARKERS) == text
