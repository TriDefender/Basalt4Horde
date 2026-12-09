"""Unit tests for basalt_worker.core.thinking: think-block detection and stripping."""

from basalt_worker.core.thinking import THINK_CLOSE, THINK_OPEN, strip_think, thinking_is_open


class TestThinkingIsOpen:
    def test_no_block_at_all_is_closed(self):
        assert thinking_is_open("") is False
        assert thinking_is_open("just an answer, no tags") is False

    def test_open_block_is_open(self):
        assert thinking_is_open("<think>reasoning") is True
        assert thinking_is_open("<think>") is True

    def test_closed_block_is_closed(self):
        assert thinking_is_open("<think>reasoning</think>") is False
        assert thinking_is_open("<think>reasoning</think>the answer") is False

    def test_reopened_block_after_a_closed_one_is_open(self):
        assert thinking_is_open("<think>a</think>answer<think>b") is True

    def test_last_close_wins_over_earlier_open(self):
        assert thinking_is_open("<think>a</think>answer</think>") is False

    def test_close_without_open_is_not_open(self):
        assert thinking_is_open("text</think>") is False

    def test_constants_are_the_tag_pair(self):
        assert THINK_OPEN == "<think>" and THINK_CLOSE == "</think>"


class TestStripThink:
    def test_strips_a_leading_closed_block_and_following_whitespace(self):
        assert strip_think("<think>\nreasoning\n</think>\n\nthe answer") == "the answer"

    def test_block_prefixed_by_whitespace_is_stripped(self):
        assert strip_think("  <think>x</think> rest") == "rest"

    def test_unclosed_block_yields_empty_string(self):
        assert strip_think("<think>still reasoning") == ""
        assert strip_think("<think>") == ""

    def test_text_without_a_leading_block_is_unchanged(self):
        text = "plain answer"
        assert strip_think(text) == text

    def test_block_after_inner_text_is_left_in_place(self):
        text = "intro <think>side note</think> outro"
        assert strip_think(text) == text

    def test_empty_text_is_unchanged(self):
        assert strip_think("") == ""
