"""Sampler-gate rules: which optional samplers switch on, output flags, stop backfill,
unsupported-sampler notes and the frozen name tables."""

from basalt_worker.core.samplers import (
    BASEALT_SAMPLER_ORDER,
    KOBOLDAI_STOCK_ORDER,
    MORE_SAMPLERS_KEYS,
    RAW_PASSTHROUGH,
    RMSPCH_CHARS,
    STOP_LIMIT,
    TOP_K_NARROW,
    TRIMINC_ENDINGS,
    apply_output_flags,
    backfill_stop,
    fmt_rmblln,
    fmt_rmspch,
    fmt_triminc,
    is_number,
    more_sampler_keys,
    unsupported_sampler_notes,
)


def test_passthrough_names_match_the_contract() -> None:
    assert RAW_PASSTHROUGH == (
        "temperature",
        "top_p",
        "top_k",
        "min_p",
        "tfs",
        "typical",
        "top_a",
        "xtc_threshold",
        "xtc_probability",
        "dynatemp_min",
        "dynatemp_max",
        "dynatemp_exponent",
        "dynatemp_range",
        "smoothing_factor",
        "smoothing_curve",
        "rep_pen",
        "rep_pen_range",
    )


def test_more_sampler_key_names_match_the_contract() -> None:
    assert MORE_SAMPLERS_KEYS == (
        "tfs",
        "typical",
        "top_a",
        "xtc_probability",
        "xtc_threshold",
        "dynatemp_min",
        "dynatemp_max",
        "dynatemp_exponent",
        "dynatemp_range",
        "smoothing_factor",
        "smoothing_curve",
    )


def test_sampler_orders_and_limits_match_the_engine_contract() -> None:
    assert BASEALT_SAMPLER_ORDER == [6, 0, 1, 3, 4, 2, 5]
    assert KOBOLDAI_STOCK_ORDER == [6, 0, 1, 2, 3, 4, 5]
    assert TOP_K_NARROW == 64
    assert STOP_LIMIT == 4


def test_rmspch_and_triminc_tables_match_the_legacy_definitions() -> None:
    assert RMSPCH_CHARS == "#/@%}{+=~|\\^<>"
    assert TRIMINC_ENDINGS == (".", "!", "?", "…", "。", "！", "？", "\u201d", "\u2019", ")")


def test_is_number_accepts_real_numbers_only() -> None:
    assert is_number(0)
    assert is_number(1)
    assert is_number(1.5)
    assert is_number(-2)
    assert not is_number(True)
    assert not is_number(False)
    assert not is_number("1")
    assert not is_number(None)


def test_no_optional_sampler_is_on_for_an_empty_request() -> None:
    assert more_sampler_keys({}) == []


def test_tfs_counts_only_strictly_between_zero_and_one() -> None:
    assert more_sampler_keys({"tfs": 0.8}) == ["tfs"]
    assert more_sampler_keys({"tfs": 0}) == []
    assert more_sampler_keys({"tfs": 1}) == []
    assert more_sampler_keys({"tfs": 1.0}) == []
    assert more_sampler_keys({"tfs": -0.5}) == []


def test_typical_counts_only_strictly_between_zero_and_one() -> None:
    assert more_sampler_keys({"typical": 0.8}) == ["typical"]
    assert more_sampler_keys({"typical": 0}) == []
    assert more_sampler_keys({"typical": 1.0}) == []


def test_top_a_counts_above_zero() -> None:
    assert more_sampler_keys({"top_a": 0.1}) == ["top_a"]
    assert more_sampler_keys({"top_a": 0}) == []


def test_xtc_probability_counts_above_zero_but_threshold_alone_is_no_gate() -> None:
    assert more_sampler_keys({"xtc_probability": 0.1}) == ["xtc_probability"]
    assert more_sampler_keys({"xtc_probability": 0}) == []
    assert more_sampler_keys({"xtc_threshold": 0.9}) == []


def test_dynatemp_counts_when_min_and_max_differ() -> None:
    assert more_sampler_keys({"dynatemp_min": 0.7, "dynatemp_max": 1.2}) == ["dynatemp"]
    assert more_sampler_keys({"dynatemp_min": 1.0, "dynatemp_max": 1.0}) == []
    assert more_sampler_keys({"dynatemp_min": 0.7}) == []  # max missing: not a pair


def test_dynatemp_counts_when_range_is_above_zero() -> None:
    assert more_sampler_keys({"dynatemp_range": 1.5}) == ["dynatemp"]
    assert more_sampler_keys({"dynatemp_range": 0}) == []
    assert more_sampler_keys({"dynatemp_min": 1.0, "dynatemp_max": 1.0, "dynatemp_range": 0.5}) == ["dynatemp"]


def test_smoothing_counts_above_zero() -> None:
    assert more_sampler_keys({"smoothing_factor": 0.2}) == ["smoothing"]
    assert more_sampler_keys({"smoothing_factor": 0}) == []


def test_booleans_never_count_as_sampler_numbers() -> None:
    assert more_sampler_keys({"tfs": True, "typical": True, "top_a": True}) == []
    assert more_sampler_keys({"xtc_probability": True, "smoothing_factor": True}) == []
    assert more_sampler_keys({"dynatemp_min": True, "dynatemp_max": 2.0}) == []
    assert more_sampler_keys({"dynatemp_range": True}) == []


def test_keys_are_reported_in_gate_order() -> None:
    req = {
        "smoothing_factor": 0.2,
        "tfs": 0.8,
        "dynatemp_min": 0.7,
        "dynatemp_max": 1.2,
        "xtc_probability": 0.1,
        "typical": 0.9,
        "top_a": 0.1,
    }
    assert more_sampler_keys(req) == ["tfs", "typical", "top_a", "xtc_probability", "dynatemp", "smoothing"]


def test_rmblln_collapses_two_or_more_newlines_into_one() -> None:
    assert fmt_rmblln("a\n\nb") == "a\nb"
    assert fmt_rmblln("a\n\n\n\nb") == "a\nb"
    assert fmt_rmblln("a\nb") == "a\nb"
    assert fmt_rmblln("a b") == "a b"


def test_rmspch_removes_every_special_character() -> None:
    text = "a#b/c@d%e}f{g+h=i~j|k\\l^m<n>o"
    assert fmt_rmspch(text) == "abcdefghijklmno"


def test_triminc_drops_a_trailing_incomplete_sentence() -> None:
    assert fmt_triminc("One. Two! Three? junk") == "One. Two! Three?"
    assert fmt_triminc("Ends mid word without punct") == ""


def test_triminc_keeps_text_that_already_ends_on_a_sentence_end() -> None:
    assert fmt_triminc("All done.") == "All done."


def test_triminc_treats_unicode_and_closing_quotes_as_sentence_ends() -> None:
    assert fmt_triminc("问题？junk") == "问题？"
    assert fmt_triminc("He said “hi.”more") == "He said “hi.”"
    assert fmt_triminc("It’s done…well") == "It’s done…"


def test_triminc_on_empty_text_stays_empty() -> None:
    assert fmt_triminc("") == ""


def test_singleline_keeps_only_the_first_line() -> None:
    assert apply_output_flags("first\nsecond\nthird", {"singleline": True}) == "first"


def test_frmtrmblln_collapses_blank_lines() -> None:
    assert apply_output_flags("a\n\n\nb", {"frmtrmblln": True}) == "a\nb"


def test_frmtrmspch_removes_special_characters() -> None:
    assert apply_output_flags("a#b", {"frmtrmspch": True}) == "ab"


def test_frmttriminc_trims_the_incomplete_tail() -> None:
    assert apply_output_flags("Done. junk", {"frmttriminc": True}) == "Done."


def test_singleline_runs_before_triminc() -> None:
    # singleline cuts at the first line first; triminc then only sees "First. done".
    assert apply_output_flags("First. done\njunk. tail", {"singleline": True, "frmttriminc": True}) == "First."


def test_all_flags_apply_in_the_legacy_order() -> None:
    payload = {"singleline": True, "frmtrmblln": True, "frmtrmspch": True, "frmttriminc": True}
    assert apply_output_flags("The end.\n\nx#y more", payload) == "The end."


def test_absent_flags_leave_text_unchanged() -> None:
    text = "a\n\nb#c. "
    assert apply_output_flags(text, {}) == text
    assert (
        apply_output_flags(text, {"singleline": False, "frmtrmblln": False, "frmtrmspch": False, "frmttriminc": False})
        == text
    )


def test_backfill_appends_the_single_stop_on_a_stop_finish() -> None:
    assert backfill_stop("text that ended", ["###"], "stop") == "text that ended###"


def test_backfill_does_nothing_with_several_stops() -> None:
    assert backfill_stop("text", ["a", "b"], "stop") == "text"


def test_backfill_does_nothing_for_a_non_stop_finish() -> None:
    assert backfill_stop("text", ["###"], "length") == "text"


def test_backfill_does_nothing_without_stops() -> None:
    assert backfill_stop("text", [], "stop") == "text"


def test_mirostat_above_zero_is_reported() -> None:
    assert unsupported_sampler_notes({}) == []
    assert unsupported_sampler_notes({"mirostat": 0}) == []
    assert unsupported_sampler_notes({"mirostat": 2}) == ["mirostat=2"]
    assert unsupported_sampler_notes({"mirostat": 0.5}) == ["mirostat=0.5"]


def test_rep_pen_slope_is_reported_except_the_kobold_defaults() -> None:
    assert unsupported_sampler_notes({"rep_pen_slope": 0}) == []
    assert unsupported_sampler_notes({"rep_pen_slope": 0.0}) == []
    assert unsupported_sampler_notes({"rep_pen_slope": 1}) == []
    assert unsupported_sampler_notes({"rep_pen_slope": 1.0}) == []
    assert unsupported_sampler_notes({"rep_pen_slope": 0.5}) == ["rep_pen_slope=0.5"]


def test_only_a_custom_sampler_order_is_reported() -> None:
    assert unsupported_sampler_notes({"sampler_order": KOBOLDAI_STOCK_ORDER}) == []
    assert unsupported_sampler_notes({"sampler_order": BASEALT_SAMPLER_ORDER}) == []
    assert unsupported_sampler_notes({"sampler_order": []}) == []
    assert unsupported_sampler_notes({"sampler_order": "6,0,1,2"}) == []  # not a list
    assert unsupported_sampler_notes({"sampler_order": [0, 1, 2, 3, 4, 5, 6]}) == [
        "sampler_order=[0, 1, 2, 3, 4, 5, 6]"
    ]


def test_notes_come_out_in_mirostat_slope_order_order() -> None:
    notes = unsupported_sampler_notes({"mirostat": 1, "rep_pen_slope": 0.9, "sampler_order": [0]})
    assert notes == ["mirostat=1", "rep_pen_slope=0.9", "sampler_order=[0]"]
