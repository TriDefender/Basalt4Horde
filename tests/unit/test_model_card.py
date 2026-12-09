"""Behaviour of the model card derivation: provenance, engine gates and horde-driven notes."""

from __future__ import annotations

from typing import Any

from basalt_worker.core.model_card import (
    ADVERTISED_CONTEXT_CAP,
    BRIDGE_BACKED_FEATURES,
    DEFAULT_IMAGE_TRANSPORTS,
    GRAMMAR_GATED_FEATURES,
    CardOverrides,
    EngineFacts,
    HordeFacts,
    ModelCard,
    build_card,
    suggest_model_names,
)

SOURCES = {"engine", "probe", "horde", "user", "default"}

READY_ENGINE: dict[str, Any] = {
    "reachable": True,
    "is_basalt": True,
    "model_id": "test-model",
    "n_ctx": 8192,
    "loaded": True,
    "concurrency": 2,
}


def ready_engine(**changes: Any) -> EngineFacts:
    """A reachable, loaded Basalt with a known model; keyword arguments override any fact."""
    facts: dict[str, Any] = {**READY_ENGINE, **changes}
    return EngineFacts(**facts)


def make_card(
    engine_facts: EngineFacts | None = None,
    horde_facts: HordeFacts | None = None,
    overrides: CardOverrides | None = None,
    vision_probe: bool | None = None,
) -> ModelCard:
    """Build a card from a ready engine unless the test supplies its own inputs."""
    return build_card(
        engine_facts or ready_engine(),
        horde_facts or HordeFacts(),
        overrides or CardOverrides(),
        vision_probe,
    )


def test_ready_when_engine_reachable_loaded_and_model_id_known() -> None:
    assert make_card().is_ready() is True


def test_not_ready_when_engine_unreachable() -> None:
    assert make_card(ready_engine(reachable=False)).is_ready() is False


def test_not_ready_when_engine_not_loaded() -> None:
    assert make_card(ready_engine(loaded=False)).is_ready() is False


def test_not_ready_without_any_model_id() -> None:
    built = make_card(ready_engine(model_id=None))
    assert built.get("models") == []
    assert built.is_ready() is False


def test_override_name_alone_can_make_the_card_ready() -> None:
    """An explicit model name is an advertisement even before the engine reports an id."""
    built = make_card(ready_engine(model_id=None), overrides=CardOverrides(model_name="my-name"))
    assert built.is_ready() is True


def test_context_length_leaves_headroom_below_engine_n_ctx() -> None:
    assert make_card(ready_engine(n_ctx=8192)).get("max_context_length") == 8192 - 256


def test_context_length_clamped_to_advertised_cap() -> None:
    assert make_card(ready_engine(n_ctx=2_000_000)).get("max_context_length") == ADVERTISED_CONTEXT_CAP


def test_context_length_clamped_up_to_horde_minimum() -> None:
    assert make_card(ready_engine(n_ctx=100)).get("max_context_length") == 80


def test_context_length_falls_back_with_note_when_engine_reports_no_context() -> None:
    field = make_card(ready_engine(n_ctx=None)).fields["max_context_length"]
    assert field.value == 8192
    assert field.note == "engine reports no context; using 8192"


def test_context_length_override_wins_with_user_source() -> None:
    field = make_card(overrides=CardOverrides(max_context_length=4096)).fields["max_context_length"]
    assert field.value == 4096
    assert field.source == "user"


def test_max_length_defaults_to_half_the_advertised_context() -> None:
    assert make_card().get("max_length") == (8192 - 256) // 2


def test_max_length_default_source_is_default() -> None:
    assert make_card().fields["max_length"].source == "default"


def test_max_length_override_used_with_user_source() -> None:
    field = make_card(overrides=CardOverrides(max_length=1234)).fields["max_length"]
    assert field.value == 1234
    assert field.source == "user"


def test_max_length_clamped_up_to_horde_minimum() -> None:
    assert make_card(overrides=CardOverrides(max_length=1)).get("max_length") == 16


def test_max_length_clamped_down_to_horde_maximum() -> None:
    assert make_card(overrides=CardOverrides(max_length=10**9)).get("max_length") == 16384


def test_threads_come_from_engine_concurrency() -> None:
    field = make_card(ready_engine(concurrency=8)).fields["threads"]
    assert field.value == 8
    assert field.source == "engine"


def test_threads_fall_back_to_one_with_note_without_engine_slots() -> None:
    field = make_card(ready_engine(concurrency=None)).fields["threads"]
    assert field.value == 1
    assert field.note == "engine reports no slot count; using 1"


def test_threads_clamped_to_horde_maximum() -> None:
    assert make_card(ready_engine(concurrency=500)).get("threads") == 50


def test_threads_override_wins_with_user_source() -> None:
    field = make_card(overrides=CardOverrides(threads=3)).fields["threads"]
    assert field.value == 3
    assert field.source == "user"


def test_models_prefer_the_user_name_over_the_engine_id() -> None:
    built = make_card(overrides=CardOverrides(model_name="my-name"))
    assert built.get("models") == ["my-name"]
    assert built.fields["models"].source == "user"
    assert built.engine_model_id == "test-model"


def test_model_id_mirrors_the_advertised_name_when_chat_is_on() -> None:
    assert make_card(overrides=CardOverrides(model_name="my-name")).get("model_id") == "my-name"


def test_model_note_marks_known_names() -> None:
    built = make_card(horde_facts=HordeFacts(known_models=frozenset({"test-model"})))
    assert built.fields["models"].note == "listed in the horde's model reference"


def test_model_note_warns_and_suggests_for_unknown_names() -> None:
    built = make_card(horde_facts=HordeFacts(known_models=frozenset({"test-model-lite", "unrelated"})))
    note = built.fields["models"].note
    assert note.startswith("unknown to the horde: uptime kudos x0.5, priced as a 2.7B model")
    assert "suggestions: test-model-lite" in note


def test_model_note_stays_plain_when_the_horde_reference_is_empty() -> None:
    built = make_card(horde_facts=HordeFacts(known_models=frozenset()))
    assert built.fields["models"].note == ""


def test_auto_feature_set_is_the_bridge_defaults_sorted() -> None:
    """Auto mode advertises the bridge-backed and grammar-gated sets plus vision/overflow,
    never single_tool_call_enforced; vision stays off without an image modality."""
    built = make_card()
    expected = sorted(BRIDGE_BACKED_FEATURES | GRAMMAR_GATED_FEATURES | {"prompt_overflow_refused"})
    assert built.features() == tuple(expected)
    for name in BRIDGE_BACKED_FEATURES | {"prompt_overflow_refused"}:
        assert built.fields[name].source == "default"
    for name in GRAMMAR_GATED_FEATURES:
        assert built.fields[name].source == "engine"


def test_chat_disabled_removes_every_chat_field() -> None:
    built = make_card(overrides=CardOverrides(chat_jobs=False))
    for absent in ("chat_features", "chat_limits", "model_id", "image_transports", "seed"):
        assert absent not in built.fields
    assert built.features() == ()
    assert built.get("prompt_jobs") is True


def test_chat_jobs_engine_disabled_for_non_basalt() -> None:
    field = make_card(ready_engine(is_basalt=False)).fields["chat_jobs"]
    assert field.value is False
    assert field.source == "engine"
    assert field.note == "engine is not Basalt"


def test_chat_jobs_user_disable_has_user_source() -> None:
    field = make_card(overrides=CardOverrides(chat_jobs=False)).fields["chat_jobs"]
    assert field.value is False
    assert field.source == "user"


def test_vision_advertised_with_probe_confirmation_and_probe_source() -> None:
    built = make_card(ready_engine(input_modalities=("text", "image")), vision_probe=True)
    assert "vision" in built.features()
    assert built.fields["vision"].source == "probe"


def test_vision_dropped_when_probe_refused() -> None:
    built = make_card(ready_engine(input_modalities=("text", "image")), vision_probe=False)
    assert "vision" not in built.features()
    assert "image_transports" not in built.fields


def test_vision_kept_on_inconclusive_probe_with_engine_source() -> None:
    """An inconclusive probe keeps vision advertised from the modality alone."""
    built = make_card(ready_engine(input_modalities=("text", "image")), vision_probe=None)
    assert "vision" in built.features()
    assert built.fields["vision"].source == "engine"
    assert built.fields["chat_features"].source == "engine"


def test_vision_dropped_without_image_modality() -> None:
    built = make_card(ready_engine(input_modalities=("text",)), vision_probe=True)
    assert "vision" not in built.features()


def test_vision_dropped_by_off_override() -> None:
    built = make_card(
        ready_engine(input_modalities=("text", "image")),
        overrides=CardOverrides(vision="off"),
        vision_probe=True,
    )
    assert "vision" not in built.features()
    assert "image_transports" not in built.fields


def test_grammar_gated_features_dropped_when_constrained_decoding_is_off() -> None:
    features = make_card(ready_engine(constrained_decoding=False)).features()
    assert not set(GRAMMAR_GATED_FEATURES) & set(features)
    assert set(BRIDGE_BACKED_FEATURES) <= set(features)


def test_grammar_gated_features_kept_when_constrained_decoding_unknown() -> None:
    assert set(GRAMMAR_GATED_FEATURES) <= set(make_card(ready_engine(constrained_decoding=None)).features())


def test_engine_gates_apply_even_to_user_feature_overrides() -> None:
    """A user-chosen feature set may not declare grammar features a grammar-off engine refuses."""
    built = make_card(
        ready_engine(constrained_decoding=False), overrides=CardOverrides(chat_features=("tools", "seed"))
    )
    assert built.features() == ("seed",)


def test_vision_gate_applies_even_to_user_feature_overrides() -> None:
    built = make_card(overrides=CardOverrides(chat_features=("vision",)))
    assert built.features() == ()


def test_overflow_refused_advertised_by_default() -> None:
    built = make_card()
    assert "prompt_overflow_refused" in built.features()
    assert built.fields["prompt_overflow_refused"].source == "default"


def test_overflow_refused_dropped_when_engine_clamps() -> None:
    assert "prompt_overflow_refused" not in make_card(ready_engine(fit_max_tokens=True)).features()


def test_overflow_refused_off_override_drops_it() -> None:
    built = make_card(overrides=CardOverrides(prompt_overflow_refused="off"))
    assert "prompt_overflow_refused" not in built.features()
    assert built.fields["chat_features"].note == ""


def test_overflow_refused_on_override_survives_with_fit_max_tokens_off() -> None:
    built = make_card(ready_engine(fit_max_tokens=False), overrides=CardOverrides(prompt_overflow_refused="on"))
    assert "prompt_overflow_refused" in built.features()


def test_overflow_refused_on_override_beaten_by_fit_max_tokens_gets_note() -> None:
    built = make_card(ready_engine(fit_max_tokens=True), overrides=CardOverrides(prompt_overflow_refused="on"))
    assert "prompt_overflow_refused" not in built.features()
    assert built.fields["chat_features"].note == "engine clamps instead of refusing (fit-max-tokens)"


def test_unknown_override_feature_names_are_dropped() -> None:
    built = make_card(overrides=CardOverrides(chat_features=("seed", "telepathy")))
    assert built.features() == ("seed",)
    assert built.fields["seed"].source == "user"


def test_single_tool_call_enforced_only_enters_via_override() -> None:
    assert "single_tool_call_enforced" not in make_card().features()
    built = make_card(overrides=CardOverrides(chat_features=("single_tool_call_enforced",)))
    assert "single_tool_call_enforced" in built.features()


def test_features_are_sorted() -> None:
    features = make_card().features()
    assert features == tuple(sorted(features))


def test_image_transports_default_when_vision_advertised() -> None:
    field = make_card(ready_engine(input_modalities=("text", "image"))).fields["image_transports"]
    assert field.value == DEFAULT_IMAGE_TRANSPORTS
    assert field.source == "default"


def test_image_transports_override_wins() -> None:
    field = make_card(
        ready_engine(input_modalities=("text", "image")),
        overrides=CardOverrides(image_transports=("url",)),
    ).fields["image_transports"]
    assert field.value == ("url",)
    assert field.source == "user"


def test_image_transports_absent_without_vision() -> None:
    assert "image_transports" not in make_card().fields


def test_chat_limits_mirror_the_card_values() -> None:
    built = make_card()
    assert built.get("chat_limits") == {
        "max_context_length": built.get("max_context_length"),
        "max_length": built.get("max_length"),
    }


def test_chat_limits_carry_tools_max_temperature_when_set() -> None:
    built = make_card(overrides=CardOverrides(tools_max_temperature=0.5))
    assert built.get("chat_limits")["tools_max_temperature"] == 0.5


def test_user_flags_come_from_overrides() -> None:
    built = make_card(overrides=CardOverrides(nsfw=True, require_upfront_kudos=True, priority_usernames=("alice",)))
    assert built.fields["nsfw"].value is True
    assert built.fields["nsfw"].source == "user"
    assert built.fields["require_upfront_kudos"].value is True
    assert built.fields["priority_usernames"].value == ["alice"]


def test_extra_slow_worker_is_never_in_the_card() -> None:
    assert "extra_slow_worker" not in make_card().fields


def test_every_field_source_is_one_of_the_five() -> None:
    built = make_card(
        ready_engine(input_modalities=("text", "image")),
        horde_facts=HordeFacts(known_models=frozenset({"test-model"})),
        vision_probe=True,
    )
    assert {f.source for f in built.fields.values()} <= SOURCES


def test_probe_source_requires_a_confirmed_probe() -> None:
    cards = [
        make_card(vision_probe=None),
        make_card(vision_probe=False),
        make_card(ready_engine(input_modalities=("text", "image")), vision_probe=False),
    ]
    for built in cards:
        assert all(field.source != "probe" for field in built.fields.values())


def test_suggestions_rank_by_shared_tokens_then_containment() -> None:
    """llama-3-8b shares every engine token plus a containment bonus; llama-2-7b only 'llama'."""
    known = ["llama-3-8b", "llama-2-7b", "mistral-7b", "qwen-72b"]
    assert suggest_model_names("llama-3-8b-instruct", known) == ["llama-3-8b", "llama-2-7b"]


def test_suggestions_are_empty_when_nothing_matches() -> None:
    assert suggest_model_names("test-model", ["unrelated", "other"]) == []


def test_suggestions_respect_the_limit() -> None:
    known = ["test-model-a", "test-model-b", "test-model-c"]
    assert suggest_model_names("test-model", known, limit=2) == ["test-model-a", "test-model-b"]


def test_suggestions_break_ties_by_shorter_name_then_alphabetically() -> None:
    """All three share only 'model'; length then alphabetical order decide."""
    known = ["zz-model-longer-name", "a-model", "b-model"]
    assert suggest_model_names("worker-model", known) == ["a-model", "b-model", "zz-model-longer-name"]


def test_suggestions_are_case_insensitive() -> None:
    assert suggest_model_names("Test-Model-7B", ["TESTMODEL-7B-FULL"]) == ["TESTMODEL-7B-FULL"]


def test_containment_bonus_keeps_token_free_matches() -> None:
    """'testmodel' shares no token with 'test-model' but contains its normalised form."""
    assert suggest_model_names("test-model", ["testmodel"]) == ["testmodel"]


def test_suggestions_without_an_engine_id_are_empty() -> None:
    assert suggest_model_names(None, ["test-model"]) == []
