"""Prompt-job request mapping: raw body shape, passthrough omit rules, clamps, pops,
stops, seed bounds and the thinking budget that never enters the request."""

from typing import Any

import pytest

from basalt_worker.core.prompt_jobs import RawBuild, build_raw_request

_SEED_MAX = 2**31 - 1


def _build(payload: dict[str, Any] | None = None, **kwargs: Any) -> RawBuild:
    """`build_raw_request` with fixed defaults so each test names only what it varies."""
    base: dict[str, Any] = {"prompt": "raw story text"}
    if payload:
        base.update(payload)
    defaults: dict[str, Any] = {"prompt": "adapted story text", "think_budget": 0, "seed": 12345, "max_length_cap": 512}
    defaults.update(kwargs)
    return build_raw_request(base, **defaults)


def test_minimal_payload_yields_exactly_prompt_max_length_seed() -> None:
    build = _build()
    assert set(build.request) == {"prompt", "max_length", "seed"}
    assert build.request["prompt"] == "adapted story text"
    assert build.request["max_length"] == 80
    assert build.request["seed"] == 12345
    assert build.stops == [] and build.dropped == []


def test_missing_none_and_zero_max_length_default_to_80() -> None:
    assert _build({"max_length": None}).request["max_length"] == 80
    assert _build({"max_length": 0}).request["max_length"] == 80
    assert _build().request["max_length"] == 80


def test_max_length_is_floored_at_16() -> None:
    assert _build({"max_length": 10}).request["max_length"] == 16


def test_max_length_is_capped() -> None:
    assert _build({"max_length": 5000}).request["max_length"] == 512
    assert _build({"max_length": 200}, max_length_cap=128).request["max_length"] == 128


def test_sampler_values_pass_through_verbatim() -> None:
    payload = {
        "temperature": 0.8,
        "top_k": 40,
        "min_p": 0.05,
        "rep_pen": 1.1,
        "rep_pen_range": 512,
        "top_p": 0.9,
        "tfs": 1.0,
    }
    request = _build(payload).request
    for name, value in payload.items():
        assert request[name] == value


def test_none_empty_and_empty_list_values_are_omitted() -> None:
    payload = {"temperature": None, "top_k": "", "min_p": [], "rep_pen": 1.1}
    request = _build(payload).request
    assert "temperature" not in request
    assert "top_k" not in request
    assert "min_p" not in request
    assert request["rep_pen"] == 1.1


def test_top_p_at_or_above_one_is_omitted_below_one_is_kept() -> None:
    assert "top_p" not in _build({"top_p": 1.0}).request
    assert "top_p" not in _build({"top_p": 1.5}).request
    assert _build({"top_p": 0.99}).request["top_p"] == 0.99


def test_rep_pen_range_zero_is_omitted() -> None:
    assert "rep_pen_range" not in _build({"rep_pen_range": 0}).request
    assert "rep_pen_range" not in _build({"rep_pen_range": 0.0}).request
    assert _build({"rep_pen_range": 512}).request["rep_pen_range"] == 512


def test_keys_without_an_engine_equivalent_never_reach_the_request() -> None:
    payload = {"mirostat": 2, "sampler_order": [0, 1, 2, 3, 4, 5, 6], "rep_pen_slope": 0.5, "n": 1}
    request = _build(payload).request
    for name in ("mirostat", "sampler_order", "rep_pen_slope", "n"):
        assert name not in request


def test_stops_are_filtered_and_forwarded() -> None:
    build = _build({"stop_sequence": ["STOP", "", "END"]})
    assert build.stops == ["STOP", "END"]
    assert build.request["stop_sequence"] == ["STOP", "END"]
    assert build.dropped == []


def test_all_empty_stops_leave_no_stop_sequence_behind() -> None:
    build = _build({"stop_sequence": ["", ""]})
    assert build.stops == []
    assert "stop_sequence" not in build.request


def test_more_than_four_stops_are_cut_with_a_note() -> None:
    build = _build({"stop_sequence": ["a", "", "b", "c", "d", "e"]})
    assert build.request["stop_sequence"] == ["a", "b", "c", "d"]
    assert build.stops == ["a", "b", "c", "d"]
    assert build.dropped == ["stop_sequence cut to its first four of 5"]  # counted after filtering


def test_exactly_four_stops_are_not_cut() -> None:
    build = _build({"stop_sequence": ["a", "b", "c", "d"]})
    assert build.dropped == []
    assert build.stops == ["a", "b", "c", "d"]


def test_trim_stop_only_enters_when_the_engine_keeps_the_stop() -> None:
    assert "trim_stop" not in _build().request
    request = _build(engine_keeps_stop=True).request
    assert request["trim_stop"] is False


def test_wide_top_k_stays_when_no_list_filter_is_on() -> None:
    build = _build({"top_k": 200})
    assert build.request["top_k"] == 200
    assert build.dropped == []


def test_top_k_zero_is_clamped_when_tfs_is_on() -> None:
    build = _build({"tfs": 0.5, "top_k": 0})
    assert build.request["top_k"] == 64
    assert build.dropped == ["top_k=0 clamped to 64 (the tfs need top_k 1..64)"]


def test_top_k_above_64_is_clamped_when_dynatemp_is_on() -> None:
    build = _build({"dynatemp_min": 0.7, "dynatemp_max": 1.2, "top_k": 128})
    assert build.request["top_k"] == 64
    assert build.dropped == ["top_k=128 clamped to 64 (the dynatemp need top_k 1..64)"]


def test_clamp_note_names_every_filter_that_is_on() -> None:
    build = _build({"tfs": 0.5, "smoothing_factor": 0.5, "top_k": 0})
    assert build.dropped == ["top_k=0 clamped to 64 (the tfs, smoothing need top_k 1..64)"]


def test_valid_top_k_stays_even_when_a_filter_is_on() -> None:
    build = _build({"tfs": 0.5, "top_k": 32})
    assert build.request["top_k"] == 32
    assert build.dropped == []


def test_absent_top_k_is_not_clamped_even_when_a_filter_is_on() -> None:
    build = _build({"tfs": 0.5})
    assert "top_k" not in build.request
    assert build.dropped == []


def test_xtc_threshold_alone_never_triggers_the_clamp() -> None:
    build = _build({"xtc_threshold": 0.1, "top_k": 200})
    assert build.request["top_k"] == 200
    assert build.dropped == []


def test_unparseable_top_k_does_not_clamp() -> None:
    # int() fails -> the value is treated as already on the narrow path and left alone.
    build = _build({"tfs": 0.5, "top_k": "wide"})
    assert build.request["top_k"] == "wide"
    assert build.dropped == []


def test_more_samplers_false_pops_the_on_keys_with_a_note_each() -> None:
    build = _build({"tfs": 0.5, "top_a": 0.2, "smoothing_curve": 1.5, "top_k": 32}, more_samplers=False)
    assert "tfs" not in build.request and "top_a" not in build.request and "smoothing_curve" not in build.request
    assert build.dropped == [
        "tfs (the backend has no --more-samplers)",
        "top_a (the backend has no --more-samplers)",
        "smoothing_curve (the backend has no --more-samplers)",
    ]


def test_more_samplers_false_pops_off_values_too() -> None:
    build = _build({"tfs": 1.0, "xtc_threshold": 0.9}, more_samplers=False)
    assert "tfs" not in build.request and "xtc_threshold" not in build.request
    assert build.dropped == [
        "tfs (the backend has no --more-samplers)",
        "xtc_threshold (the backend has no --more-samplers)",
    ]


def test_more_samplers_false_pops_every_dynatemp_and_smoothing_key_individually() -> None:
    payload = {
        "dynatemp_min": 0.7,
        "dynatemp_max": 1.2,
        "dynatemp_exponent": 1.0,
        "dynatemp_range": 0.0,
        "smoothing_factor": 0.0,
        "smoothing_curve": 1.0,
    }
    build = _build(payload, more_samplers=False)
    for name in payload:
        assert name not in build.request
    assert build.dropped == [f"{name} (the backend has no --more-samplers)" for name in payload]


def test_more_samplers_true_and_none_keep_the_keys() -> None:
    payload = {"tfs": 0.5, "top_a": 0.2}
    assert _build(payload, more_samplers=True).dropped == []
    assert _build(payload, more_samplers=None).dropped == []
    assert _build(payload, more_samplers=True).request["tfs"] == 0.5


def test_clamped_top_k_is_reported_before_the_more_samplers_pops() -> None:
    build = _build({"tfs": 0.5, "top_k": 0}, more_samplers=False)
    assert build.request["top_k"] == 64
    assert build.dropped == [
        "top_k=0 clamped to 64 (the tfs need top_k 1..64)",
        "tfs (the backend has no --more-samplers)",
    ]


def test_unsupported_sampler_notes_land_in_dropped() -> None:
    build = _build({"mirostat": 2, "rep_pen_slope": 0.5})
    assert build.dropped == ["mirostat=2", "rep_pen_slope=0.5"]


def test_seed_at_the_bounds_is_accepted() -> None:
    assert _build(seed=1).request["seed"] == 1
    assert _build(seed=_SEED_MAX).request["seed"] == _SEED_MAX


@pytest.mark.parametrize("seed", [0, -1, _SEED_MAX + 1, -12345])
def test_seed_outside_1_to_2_31_minus_1_is_refused(seed: int) -> None:
    with pytest.raises(ValueError, match="seed"):
        _build(seed=seed)


def test_think_budget_rides_on_the_build_never_in_the_request() -> None:
    for budget in (0, None, 512):
        build = _build(think_budget=budget)
        assert build.think_budget == budget
        assert "think_budget" not in build.request


def test_the_payload_is_never_mutated() -> None:
    payload = {"prompt": "raw", "tfs": 0.5, "top_k": 0, "stop_sequence": ["a", "b"], "mirostat": 2}
    before = {key: list(value) if isinstance(value, list) else value for key, value in payload.items()}
    _build(payload)
    assert payload == before
