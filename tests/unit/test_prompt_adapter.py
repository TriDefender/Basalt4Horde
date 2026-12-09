"""Unit tests for basalt_worker.core.prompt_adapter: table loading, format detection, turn
parsing, re-rendering, adaptation decisions and thinking budgets. Only synthetic prompts; the
bundled tables come from the package's own adapters directory."""

import dataclasses
import json

import pytest

from basalt_worker.core.prompt_adapter import (
    DEFAULT_ADAPTERS_DIR,
    ROLES,
    THINK_OFF,
    AdapterTable,
    adapt,
    budget_of,
    detect,
    load,
    load_table,
    parse,
    prepare,
    render,
    same_markers,
)

ADAPTERS = load()
ALL_TABLES = (ADAPTERS.target, *ADAPTERS.candidates)
CHATML = ADAPTERS.target
CHATML_NOTHINK_START = "<|im_start|>assistant\n<think>\n\n</think>\n"

CHATML_PROMPT_CLOSED = (
    "<|im_start|>system\nYou are.<|im_end|>\n<|im_start|>user\nHi<|im_end|>\n<|im_start|>assistant\nHello!<|im_end|>\n"
)
CHATML_PROMPT_PREFILL = CHATML_PROMPT_CLOSED + "<|im_start|>assistant\nHel"
ALPACA_PROMPT_PREFILL = "### Instruction:\nhi\n\n### Response:\nOk"


def _table(name: str, starts: dict[str, str], gen: str = "", ends: dict[str, str] | None = None) -> AdapterTable:
    ends = ends or {}
    return AdapterTable(
        name=name,
        roles={role: {"start": starts.get(role, ""), "end": ends.get(role, "")} for role in ROLES},
        assistant_generation=gen,
    )


def _write_table(directory, name: str, **extra) -> None:
    doc = {
        "name": name,
        "roles": {
            "system": {"start": "", "end": ""},
            "user": {"start": f"{name}-u>", "end": ""},
            "assistant": {"start": f"{name}-a>", "end": ""},
        },
        "assistant_generation": "",
        **extra,
    }
    (directory / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")


# --------------------------------------------------------------------------- load_table


class TestLoadTable:
    def test_minimal_table_gets_defaults_and_properties(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps({"name": "T", "roles": {"user": {"start": "U"}, "assistant": {"start": "A", "end": "E"}}}),
            encoding="utf-8",
        )
        t = load_table(path)
        assert t.name == "T"
        assert t.user_start == "U" and t.user_end == ""
        assert t.assistant_start == "A" and t.assistant_end == "E"
        assert t.system_start == "" and t.system_end == ""
        assert t.assistant_generation == ""
        assert t.nothink_assistant_start is None

    def test_name_defaults_to_the_file_stem(self, tmp_path):
        path = tmp_path / "MyFormat.json"
        path.write_text(json.dumps({"roles": {"assistant": {"start": "A"}, "user": {"start": "U"}}}), encoding="utf-8")
        assert load_table(path).name == "MyFormat"

    def test_broken_json_names_the_file(self, tmp_path):
        path = tmp_path / "broken.json"
        path.write_text("{oops", encoding="utf-8")
        with pytest.raises(ValueError, match="broken.json"):
            load_table(path)

    def test_non_object_json_is_rejected(self, tmp_path):
        path = tmp_path / "list.json"
        path.write_text("[]", encoding="utf-8")
        with pytest.raises(ValueError, match="list.json"):
            load_table(path)

    def test_empty_name_is_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(json.dumps({"name": "", "roles": {"assistant": {"start": "A"}}}), encoding="utf-8")
        with pytest.raises(ValueError, match="'name'"):
            load_table(path)

    def test_non_object_roles_are_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(json.dumps({"name": "T", "roles": 5}), encoding="utf-8")
        with pytest.raises(ValueError, match="roles"):
            load_table(path)

    def test_non_object_role_entry_is_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps({"name": "T", "roles": {"user": "x", "assistant": {"start": "A"}}}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="roles.user"):
            load_table(path)

    def test_non_string_marker_is_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps({"name": "T", "roles": {"user": {"start": 1}, "assistant": {"start": "A"}}}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="roles.user"):
            load_table(path)

    def test_non_string_assistant_generation_is_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps({"name": "T", "roles": {"assistant": {"start": "A"}}, "assistant_generation": 3}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="assistant_generation"):
            load_table(path)

    def test_non_string_nothink_start_is_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps({"name": "T", "roles": {"assistant": {"start": "A"}}, "nothink_assistant_start": []}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="nothink_assistant_start"):
            load_table(path)

    def test_nothink_user_end_is_read(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps(
                {
                    "name": "T",
                    "roles": {"user": {"start": "U"}, "assistant": {"start": "A"}},
                    "nothink_user_end": "/nothink",
                }
            ),
            encoding="utf-8",
        )
        assert load_table(path).nothink_user_end == "/nothink"

    def test_missing_nothink_user_end_defaults_to_empty(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps({"name": "T", "roles": {"user": {"start": "U"}, "assistant": {"start": "A"}}}), encoding="utf-8"
        )
        assert load_table(path).nothink_user_end == ""

    def test_non_string_nothink_user_end_is_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps(
                {
                    "name": "T",
                    "roles": {"user": {"start": "U"}, "assistant": {"start": "A"}},
                    "nothink_user_end": 5,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="nothink_user_end"):
            load_table(path)

    def test_table_without_user_or_assistant_start_is_rejected(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(json.dumps({"name": "T", "roles": {"system": {"start": "S"}}}), encoding="utf-8")
        with pytest.raises(ValueError, match="opening marker"):
            load_table(path)


# -------------------------------------------------------------------------------- load


class TestLoad:
    def test_default_dir_serves_chatml_with_every_other_table_for_detection(self):
        names = {t.name for t in ALL_TABLES}
        assert ADAPTERS.target is CHATML
        assert {"Alpaca", "Llama-3", "Vicuna"} <= names
        assert "ChatML" not in {t.name for t in ADAPTERS.candidates}

    def test_default_dir_bundles_no_nothink_tables(self):
        assert not any(t.name.endswith("-NoThink") for t in ALL_TABLES)

    def test_chatml_nothink_variant_replaces_the_assistant_start(self):
        assert ADAPTERS.target.assistant_start == "<|im_start|>assistant\n"
        assert ADAPTERS.nothink.assistant_start == CHATML_NOTHINK_START
        assert ADAPTERS.nothink.user_start == ADAPTERS.target.user_start

    def test_table_without_nothink_start_gets_the_empty_think_block_appended(self, tmp_path):
        _write_table(tmp_path, "Foo")
        s = load(adapters_dir=tmp_path, target="Foo")
        assert s.nothink.assistant_start == "Foo-a>" + THINK_OFF

    def test_nothink_variant_swaps_the_user_end_marker_of_the_target_only(self, tmp_path):
        (tmp_path / "T.json").write_text(
            json.dumps(
                {
                    "name": "T",
                    "roles": {"user": {"start": "U>", "end": ""}, "assistant": {"start": "A>", "end": "<e>"}},
                    "nothink_assistant_start": "A!<think></think>",
                    "nothink_user_end": "/nothink",
                }
            ),
            encoding="utf-8",
        )
        s = load(adapters_dir=tmp_path, target="T")
        assert s.target.roles["user"]["end"] == ""
        assert s.nothink.roles["user"]["end"] == "/nothink"
        assert s.nothink.assistant_start == "A!<think></think>"
        assert s.nothink.roles["assistant"]["end"] == "<e>"

    def test_missing_target_raises(self, tmp_path):
        _write_table(tmp_path, "Foo")
        with pytest.raises(ValueError, match="ChatML"):
            load(adapters_dir=tmp_path)
        with pytest.raises(ValueError):
            load(target="NoSuchTable")

    def test_extra_dir_table_of_the_same_name_wins(self, tmp_path):
        (tmp_path / "ChatML.json").write_text(
            json.dumps(
                {
                    "name": "ChatML",
                    "roles": {"user": {"start": "U>", "end": ""}, "assistant": {"start": "A>", "end": ""}},
                }
            ),
            encoding="utf-8",
        )
        assert load(extra_dirs=[tmp_path]).target.user_start == "U>"

    def test_extra_dir_adds_a_new_detection_candidate(self, tmp_path):
        _write_table(tmp_path, "Foo")
        assert "Foo" in {t.name for t in load(extra_dirs=[tmp_path]).candidates}

    def test_a_later_extra_dir_wins_over_an_earlier_one(self, tmp_path):
        d1, d2 = tmp_path / "one", tmp_path / "two"
        d1.mkdir()
        d2.mkdir()
        _write_table(d1, "X")  # X-u> ...
        _write_table(d1, "ChatML")
        _write_table(d2, "X")
        (d2 / "X.json").write_text(
            json.dumps(
                {
                    "name": "X",
                    "roles": {"user": {"start": "second>", "end": ""}, "assistant": {"start": "A", "end": ""}},
                }
            ),
            encoding="utf-8",
        )
        s = load(adapters_dir=d1, extra_dirs=[d2])
        assert s.target.name == "ChatML"
        assert {t.name for t in s.candidates} == {"X"}
        assert s.candidates[0].user_start == "second>"

    def test_nothink_named_files_are_skipped(self, tmp_path):
        _write_table(tmp_path, "Foo-NoThink")
        names = {t.name for t in load(extra_dirs=[tmp_path]).candidates}
        assert "Foo" not in names and "Foo-NoThink" not in names


# ------------------------------------------------------------------------------ detect


class TestDetect:
    def test_chatml_prompt_detects_chatml(self):
        assert detect(CHATML_PROMPT_PREFILL, ALL_TABLES) is CHATML

    def test_alpaca_prompt_detects_alpaca(self):
        table = next(t for t in ALL_TABLES if t.name == "Alpaca")
        assert detect(ALPACA_PROMPT_PREFILL, ALL_TABLES) is table

    def test_llama3_prompt_detects_llama3(self):
        table = next(t for t in ALL_TABLES if t.name == "Llama-3")
        prompt = (
            "<|start_header_id|>user<|end_header_id|>\n\nhi<|eot_id|><|start_header_id|>assistant<|end_header_id|>\n\n"
        )
        assert detect(prompt, ALL_TABLES) is table

    def test_vicuna_prompt_detects_vicuna(self):
        table = next(t for t in ALL_TABLES if t.name == "Vicuna")
        assert detect("USER: hi\nASSISTANT: ", ALL_TABLES) is table

    def test_plain_prose_detects_nothing(self):
        assert detect("Once upon a time there was a dragon.", ALL_TABLES) is None

    def test_empty_candidates_detect_nothing(self):
        assert detect(CHATML_PROMPT_PREFILL, ()) is None

    def test_full_tie_goes_to_the_first_table_in_order(self):
        first = _table("First", {"assistant": "X:"})
        second = _table("Second", {"assistant": "X:"})
        assert detect("X: hi", [first, second]) is first

    def test_longer_total_match_wins_at_equal_counts(self):
        short = _table("Short", {"assistant": "AA"})
        long = _table("Long", {"assistant": "AAAA"})
        assert detect("AAAA", [short, long]) is long

    def test_more_distinct_markers_win_over_a_longer_one(self):
        one_long = _table("One", {"assistant": "AAAAAAAA"})
        two_short = _table("Two", {"user": "AA", "assistant": "BB"})
        assert detect("AAAAAAAA BB", [one_long, two_short]) is two_short

    def test_assistant_generation_marker_is_a_detection_marker(self):
        gen = _table("Gen", {"assistant": "<a>"}, gen="<gen>")
        assert detect("<gen>", [gen]) is gen


# ------------------------------------------------------------------------ same_markers


class TestSameMarkers:
    def test_a_table_matches_itself(self):
        assert same_markers(CHATML, CHATML) is True

    def test_different_formats_do_not_match(self):
        alpaca = next(t for t in ALL_TABLES if t.name == "Alpaca")
        assert same_markers(CHATML, alpaca) is False

    def test_a_single_differing_end_marker_breaks_the_match(self):
        a = _table("A", {"user": "U", "assistant": "A"}, ends={"user": "e"})
        b = _table("B", {"user": "U", "assistant": "A"}, ends={"user": "f"})
        assert same_markers(a, b) is False


# -------------------------------------------------------------------------------- parse


class TestParse:
    def test_full_chatml_conversation_including_the_open_assistant_prefill(self):
        prompt = CHATML_PROMPT_CLOSED + "<|im_start|>user\nAgain<|im_end|>\n<|im_start|>assistant\nHel"
        turns, ok = parse(prompt, CHATML)
        assert ok is True
        assert turns == [
            ("system", "You are."),
            ("user", "Hi"),
            ("assistant", "Hello!"),
            ("user", "Again"),
            ("assistant", "Hel"),
        ]

    def test_missing_end_marker_is_tolerated(self):
        turns, ok = parse("<|im_start|>user\nhi<|im_start|>assistant\n", CHATML)
        assert ok is True
        assert turns == [("user", "hi"), ("assistant", "")]

    def test_doubled_end_markers_are_cut_off(self):
        turns, _ = parse("<|im_start|>user\nhi<|im_end|>\n<|im_end|>\n<|im_start|>assistant\nyo", CHATML)
        assert turns == [("user", "hi"), ("assistant", "yo")]

    def test_bare_assistant_header_at_the_end_is_the_open_turn(self):
        prompt = "<|im_start|>user\nhi<|im_end|>\n<|im_start|>assistant"
        turns, ok = parse(prompt, CHATML)
        assert ok is True
        assert turns == [("user", "hi"), ("assistant", "")]

    def test_leading_user_text_before_an_assistant_header_becomes_a_user_turn(self):
        turns, ok = parse("Hello there\n\n### Response:\n", load_table(DEFAULT_ADAPTERS_DIR / "Alpaca.json"))
        assert ok is True
        assert turns == [("user", "Hello there"), ("assistant", "")]

    def test_leading_format_tokens_only_are_dropped(self):
        table = load_table(DEFAULT_ADAPTERS_DIR / "Llama-3.json")
        prompt = "<|begin_of_text|><|start_header_id|>user<|end_header_id|>\n\nhi<|eot_id|>"
        assert parse(prompt, table) == ([("user", "hi")], True)

    def test_no_markers_at_all_is_not_recognized(self):
        assert parse("plain prose", CHATML) == ([], False)

    def test_generation_time_opening_directly_before_the_assistant_marker_is_skipped(self):
        table = _table(
            "G",
            {"system": "<s>", "user": "<u>", "assistant": "<a> "},
            gen="<a>",
            ends={"system": "<e>", "user": "<e>", "assistant": "<e>"},
        )
        turns, ok = parse("<u>hi<e><a><a> yo", table)
        assert ok is True
        assert turns == [("user", "hi"), ("assistant", "yo")]


# ------------------------------------------------------------------------------- render


class TestRender:
    def test_last_assistant_turn_stays_unterminated(self):
        assert render([("assistant", "Hel")], CHATML) == "<|im_start|>assistant\nHel"

    def test_a_non_assistant_last_turn_is_followed_by_an_opened_assistant_turn(self):
        assert render([("user", "hi")], CHATML) == "<|im_start|>user\nhi<|im_end|>\n<|im_start|>assistant\n"

    def test_every_closed_turn_gets_its_end_marker(self):
        turns = [("system", "s"), ("user", "u"), ("assistant", "a"), ("user", "b")]
        assert render(turns, CHATML) == (
            "<|im_start|>system\ns<|im_end|>\n"
            "<|im_start|>user\nu<|im_end|>\n"
            "<|im_start|>assistant\na<|im_end|>\n"
            "<|im_start|>user\nb<|im_end|>\n"
            "<|im_start|>assistant\n"
        )

    def test_an_empty_turn_list_opens_an_assistant_turn(self):
        assert render([], CHATML) == "<|im_start|>assistant\n"


# -------------------------------------------------------------------------------- adapt


class TestAdapt:
    def test_a_target_format_prompt_ending_in_the_open_turn_is_kept(self):
        out, info = adapt(CHATML_PROMPT_PREFILL, CHATML, (CHATML, *ADAPTERS.candidates))
        assert info == {"action": "kept", "source": "ChatML"}
        assert out == CHATML_PROMPT_PREFILL

    def test_another_format_with_a_short_prefill_is_adapted(self):
        out, info = adapt(ALPACA_PROMPT_PREFILL, CHATML, ADAPTERS.candidates)
        assert info == {"action": "adapted", "source": "Alpaca"}
        assert out == "<|im_start|>user\nhi<|im_end|>\n<|im_start|>assistant\nOk"

    def test_another_format_with_a_long_prefill_is_plain(self):
        prompt = "### Instruction:\nhi\n\n### Response:\n" + "x" * 2001
        out, info = adapt(prompt, CHATML, ADAPTERS.candidates)
        assert info == {"action": "plain", "source": "Alpaca"}
        assert out == prompt.rstrip()

    def test_another_format_with_a_prefill_containing_a_blank_line_is_plain(self):
        prompt = "### Instruction:\nhi\n\n### Response:\npara one\n\npara two"
        out, info = adapt(prompt, CHATML, ADAPTERS.candidates)
        assert info == {"action": "plain", "source": "Alpaca"}
        assert out == prompt.rstrip()

    def test_another_format_ending_in_its_user_turn_is_plain(self):
        out, info = adapt("### Instruction:\nhi\n\n", CHATML, ADAPTERS.candidates)
        assert info == {"action": "plain", "source": "Alpaca"}
        assert out == "### Instruction:\nhi"

    def test_plain_prose_is_untouched_with_no_source(self):
        out, info = adapt("hello \n\n", CHATML, ADAPTERS.candidates)
        assert info == {"action": "plain", "source": None}
        assert out == "hello"


# ----------------------------------------------------------------------------- budget_of


class TestBudgetOf:
    def test_effort_none_means_thinking_off(self):
        assert budget_of({"reasoning_effort": "none"}, 512, 99) == (0, "reasoning_effort=none")

    def test_effort_high_is_three_quarters_of_max_length(self):
        assert budget_of({"reasoning_effort": "high"}, 100, None) == (75, "reasoning_effort=high")

    def test_a_tiny_budget_rounds_up_to_one_token(self):
        assert budget_of({"reasoning_effort": "minimal"}, 3, None) == (1, "reasoning_effort=minimal")

    def test_effort_matching_is_case_and_whitespace_insensitive(self):
        assert budget_of({"reasoning_effort": " LOW "}, 100, None) == (25, "reasoning_effort=low")

    def test_thinking_budget_tokens_win_without_an_effort(self):
        assert budget_of({"thinking_budget_tokens": 123}, 512, 7) == (123, "thinking_budget_tokens")

    def test_float_tokens_are_cut_to_int(self):
        assert budget_of({"thinking_budget_tokens": 12.9}, 512, None) == (12, "thinking_budget_tokens")

    def test_zero_tokens_switch_thinking_off(self):
        assert budget_of({"thinking_budget_tokens": 0}, 512, None) == (0, "thinking_budget_tokens")

    def test_boolean_tokens_are_ignored(self):
        assert budget_of({"thinking_budget_tokens": True}, 512, 7) == (7, "worker default")

    def test_negative_tokens_are_ignored(self):
        assert budget_of({"thinking_budget_tokens": -5}, 512, None) == (None, "worker default")

    def test_a_named_effort_wins_over_tokens(self):
        assert budget_of({"reasoning_effort": "low", "thinking_budget_tokens": 1}, 100, 7) == (
            25,
            "reasoning_effort=low",
        )

    def test_worker_default_is_the_last_resort(self):
        assert budget_of({}, 512, 77) == (77, "worker default")
        assert budget_of({}, 512, None) == (None, "worker default")


# ------------------------------------------------------------------------------- prepare


class TestPrepare:
    def test_plain_prompt_with_budget_zero_is_prefilled_with_the_empty_think_block(self):
        out, budget, info = prepare("hello \n\n", {}, 512, 0)
        assert out == "hello" + THINK_OFF
        assert budget == 0
        assert info["action"] == "prefilled"
        assert info["source"] is None
        assert info["thinking"] == "off"
        assert info["budget_from"] == "worker default"

    def test_plain_prompt_with_no_budget_stays_unrestricted_and_untouched(self):
        out, budget, info = prepare("hello", {}, 512, None)
        assert out == "hello"
        assert budget is None
        assert info["action"] == "plain"
        assert info["thinking"] == "unrestricted"

    def test_adapted_prompt_with_budget_zero_uses_the_nothink_assistant_start(self):
        out, budget, info = prepare(ALPACA_PROMPT_PREFILL, {"reasoning_effort": "none"}, 512, None)
        assert out == "<|im_start|>user\nhi<|im_end|>\n" + CHATML_NOTHINK_START + "Ok"
        assert budget == 0
        assert info["action"] == "adapted"
        assert info["source"] == "Alpaca"
        assert info["thinking"] == "off"
        assert info["budget_from"] == "reasoning_effort=none"

    def test_kept_prompt_with_budget_zero_is_rewritten_with_the_nothink_start(self):
        s = dataclasses.replace(ADAPTERS, candidates=(CHATML, *ADAPTERS.candidates))
        out, budget, info = prepare(CHATML_PROMPT_PREFILL, {}, 512, 0, s)
        assert budget == 0
        assert info["action"] == "adapted"
        assert out.endswith(CHATML_NOTHINK_START + "Hel")
        assert "<think>" in out

    def test_adapted_prompt_with_a_positive_budget_keeps_the_model_thinking(self):
        out, budget, info = prepare(ALPACA_PROMPT_PREFILL, {"thinking_budget_tokens": 50}, 512, None)
        assert out == "<|im_start|>user\nhi<|im_end|>\n<|im_start|>assistant\nOk"
        assert budget == 50
        assert info["action"] == "adapted"
        assert info["thinking"] == "budget"
        assert info["budget_from"] == "thinking_budget_tokens"

    def test_a_named_effort_overrides_a_worker_default_of_off(self):
        out, budget, info = prepare(ALPACA_PROMPT_PREFILL, {"reasoning_effort": "high"}, 100, 0)
        assert budget == 75
        assert info["thinking"] == "budget"
        assert out.endswith("<|im_start|>assistant\nOk")  # no empty think block was inserted

    def test_adapters_dir_and_target_are_used_when_no_set_is_given(self, tmp_path):
        (tmp_path / "ChatML.json").write_text(
            json.dumps(
                {
                    "name": "ChatML",
                    "roles": {"user": {"start": "U>", "end": ""}, "assistant": {"start": "A>", "end": ""}},
                }
            ),
            encoding="utf-8",
        )
        _write_table(tmp_path, "Foo")
        out, budget, info = prepare("Foo-u>hiFoo-a>Ok", {}, 512, 0, adapters_dir=tmp_path)
        assert budget == 0
        assert info["source"] == "Foo"
        assert info["action"] == "adapted"
        assert out == "U>hiA>" + THINK_OFF + "Ok"  # the custom ChatML target, thinking off appended

    def test_thinking_off_renders_the_nothink_user_end_and_assistant_start(self, tmp_path):
        markers = {"user": {"start": "U>", "end": ""}, "assistant": {"start": "A>", "end": "<e>"}}
        (tmp_path / "T.json").write_text(
            json.dumps(
                {
                    "name": "T",
                    "roles": markers,
                    "nothink_assistant_start": "A!<think></think>",
                    "nothink_user_end": "/nothink",
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "S.json").write_text(json.dumps({"name": "S", "roles": markers}), encoding="utf-8")
        out, budget, info = prepare("U>hiA>Ok", {}, 512, 0, adapters_dir=tmp_path, target="T")
        assert budget == 0
        assert info["thinking"] == "off"
        assert out == "U>hi/nothinkA!<think></think>Ok"


# ---------------------------------------------------------------------- bundled tables


class TestBundledTables:
    def test_every_bundled_table_loads_with_opening_markers(self):
        paths = sorted(DEFAULT_ADAPTERS_DIR.glob("*.json"))
        assert len(paths) == 25  # 28 legacy marker tables, the four -NoThink ones merged in
        names = set()
        for path in paths:
            table = load_table(path)
            assert table.assistant_start, path.name
            assert table.user_start, path.name
            assert not table.name.endswith("-NoThink")
            names.add(table.name)
        assert {"ChatML", "Alpaca", "Llama-3", "Vicuna"} <= names

    def test_only_the_glm_tables_carry_the_nothink_user_end(self):
        for path in sorted(DEFAULT_ADAPTERS_DIR.glob("*.json")):
            table = load_table(path)
            expected = "/nothink" if path.stem in ("GLM-4", "GLM-4.7") else ""
            assert table.nothink_user_end == expected, path.name
