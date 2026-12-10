"""Unit tests for the settings models: defaults, range/choice validation, name rules, identity freeze."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from basalt_worker.config.settings import (
    CardOverrideSettings,
    EngineSettings,
    HordeSettings,
    Settings,
    UiSettings,
    WorkerSettings,
)


@pytest.mark.parametrize("field", ["config_dirs", "model_dirs"])
def test_quoted_directory_from_saved_settings(field: str) -> None:
    path = r"D:\Example Models\Basalt"
    settings = Settings.model_validate({"engine": {field: [f' "{path}" ']}})
    assert settings.engine.model_dump()[field] == [path]
    with pytest.raises(ValidationError):
        EngineSettings.model_validate({field: [f'"{path}']})


def test_defaults_are_valid_and_complete() -> None:
    """A bare Settings() must validate and carry every documented default value."""
    settings = Settings()
    assert settings.horde.url == "https://aihorde.net"
    assert settings.horde.poll_interval_s == 1.0
    assert settings.horde.monitor_interval_s == 20.0
    assert settings.horde.models_refresh_interval_s == 300.0
    assert re.fullmatch(r"BasaltWorker-\d{4}", settings.worker.name)
    assert settings.worker.sampler_policy == "closest"
    assert settings.worker.prompt_thinking == "off"
    assert settings.worker.auto_think_off is True
    assert settings.worker.stop_drain_timeout_s == 120.0
    assert settings.worker.exit_drain_timeout_s == 30.0
    assert settings.worker.maintenance_on_stop is True
    assert settings.worker.maintenance_message == "Stopped by its operator (BasaltWorker)"
    assert settings.worker.fault_guard_auto_pause is False
    assert settings.engine.mode == "attached"
    assert settings.engine.url == "http://127.0.0.1:8080"
    assert settings.engine.more_samplers is True
    assert settings.engine.auto_restart is True
    assert settings.engine.start_timeout_s == 900.0
    assert settings.card.priority_usernames == []
    assert settings.adapters.target == "ChatML"
    assert settings.adapters.extra_dirs == []
    assert settings.ui.log_level == "INFO"
    assert settings.ui.show_prompts is False


@pytest.mark.parametrize(
    ("model", "field", "bad_value"),
    [
        (HordeSettings, "poll_interval_s", 0.5),
        (HordeSettings, "monitor_interval_s", 4.9),
        (HordeSettings, "models_refresh_interval_s", 29.0),
        (WorkerSettings, "stop_drain_timeout_s", -0.1),
        (WorkerSettings, "exit_drain_timeout_s", -1.0),
        (WorkerSettings, "maintenance_message", "x" * 1001),
        (EngineSettings, "start_timeout_s", 9.0),
        (CardOverrideSettings, "max_length", 0),
        (CardOverrideSettings, "max_length", 16385),
        (CardOverrideSettings, "max_context_length", 79),
        (CardOverrideSettings, "max_context_length", 1_048_577),
        (CardOverrideSettings, "threads", 0),
        (CardOverrideSettings, "threads", 51),
        (CardOverrideSettings, "tools_max_temperature", -0.5),
    ],
)
def test_out_of_range_values_are_rejected(model: type, field: str, bad_value: float) -> None:
    """Every documented numeric range rejects values below and above its bounds."""
    with pytest.raises(ValidationError):
        model(**{field: bad_value})


@pytest.mark.parametrize(
    ("model", "field", "good_value"),
    [
        (HordeSettings, "poll_interval_s", 1.0),
        (HordeSettings, "monitor_interval_s", 5.0),
        (HordeSettings, "models_refresh_interval_s", 30.0),
        (WorkerSettings, "stop_drain_timeout_s", 0.0),
        (WorkerSettings, "exit_drain_timeout_s", 0.0),
        (WorkerSettings, "maintenance_message", "x" * 1000),
        (EngineSettings, "start_timeout_s", 10.0),
        (CardOverrideSettings, "max_length", 1),
        (CardOverrideSettings, "max_length", 15),
        (CardOverrideSettings, "max_length", 16384),
        (CardOverrideSettings, "max_context_length", 80),
        (CardOverrideSettings, "max_context_length", 1_048_576),
        (CardOverrideSettings, "threads", 1),
        (CardOverrideSettings, "threads", 50),
        (CardOverrideSettings, "tools_max_temperature", 0.0),
    ],
)
def test_boundary_values_are_accepted(model: type, field: str, good_value: float) -> None:
    """The exact bounds of every documented range are valid."""
    assert getattr(model(**{field: good_value}), field) == good_value


@pytest.mark.parametrize(
    ("model", "field", "bad_choice"),
    [
        (EngineSettings, "mode", "bogus"),
        (EngineSettings, "mode", "MANAGED"),
        (CardOverrideSettings, "vision", "yes"),
        (CardOverrideSettings, "prompt_overflow_refused", "maybe"),
        (UiSettings, "log_level", "debug"),
        (UiSettings, "log_level", "TRACE"),
        (WorkerSettings, "sampler_policy", "fastest"),
        (WorkerSettings, "prompt_thinking", "auto"),
    ],
)
def test_invalid_choices_are_rejected(model: type, field: str, bad_choice: str) -> None:
    """Literal fields accept only their documented values, case-sensitively."""
    with pytest.raises(ValidationError):
        model(**{field: bad_choice})


@pytest.mark.parametrize(
    "bad_name",
    ["abcd", "a", "", "x" * 101, "my colab worker", "Colab Worker", "google-worker", "TPU box", "the googleads fan"],
)
def test_invalid_worker_names_are_rejected(bad_name: str) -> None:
    """Names shorter than 5 or longer than 100 characters, or containing colab/tpu/google, are invalid."""
    with pytest.raises(ValidationError):
        WorkerSettings(name=bad_name)


@pytest.mark.parametrize(
    "good_name",
    ["abcde", "My Worker 42", "BasaltWorker-0007", "x" * 100],
)
def test_valid_worker_names_are_accepted(good_name: str) -> None:
    """Any 5..100 character name without the forbidden substrings is valid."""
    assert WorkerSettings(name=good_name).name == good_name


@pytest.mark.parametrize("key", ["bridge_agent", "agent", "api_key", "apikey"])
def test_identity_and_key_fields_do_not_exist_at_top_level(key: str) -> None:
    """Nothing may configure the bridge agent or smuggle in a key through settings (G2/G3)."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(**{key: "not-a-setting"})
    assert key in str(exc_info.value)


@pytest.mark.parametrize("key", ["bridge_agent", "agent"])
def test_identity_fields_do_not_exist_inside_a_section(key: str) -> None:
    """The forbidden keys are rejected in every section too, not only at the top level."""
    with pytest.raises(ValidationError):
        Settings(worker={key: "not-a-setting"})
    with pytest.raises(ValidationError):
        Settings(horde={key: "not-a-setting"})


def test_unknown_top_level_key_is_rejected() -> None:
    """extra=forbid rejects unknown keys at the top level, naming them."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(**{"budget": 1})
    assert "budget" in str(exc_info.value)


def test_unknown_section_key_is_rejected() -> None:
    """extra=forbid rejects unknown keys inside a section, naming them."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(horde={"bogus": 1})
    assert "bogus" in str(exc_info.value)


def test_card_overrides_default_to_auto_none() -> None:
    """Every optional card override is None ("auto") by default."""
    card = CardOverrideSettings()
    assert card.model_name is None
    assert card.max_length is None
    assert card.max_context_length is None
    assert card.threads is None
    assert card.chat_features is None
    assert card.image_transports is None
    assert card.tools_max_temperature is None
    assert card.vision == "auto"
    assert card.prompt_overflow_refused == "auto"
    assert card.priority_usernames == []


@pytest.mark.parametrize("bad_url", ["aihorde.net", "ftp://aihorde.net", "", "https://", "/only/a/path"])
def test_horde_url_requires_an_http_s_url(bad_url: str) -> None:
    """The horde URL must carry an http(s) scheme and a host."""
    with pytest.raises(ValidationError):
        HordeSettings(url=bad_url)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://aihorde.net/", "https://aihorde.net"),
        ("https://aihorde.net", "https://aihorde.net"),
        ("http://horde.example.test/api/", "http://horde.example.test/api"),
    ],
)
def test_horde_url_loses_its_trailing_slash(url: str, expected: str) -> None:
    """A trailing slash is stripped so URL joins never double up."""
    assert HordeSettings(url=url).url == expected


def test_assignment_is_revalidated() -> None:
    """validate_assignment re-runs validators and constraints on field assignment."""
    settings = Settings()
    with pytest.raises(ValidationError):
        settings.ui.log_level = "debug"  # type: ignore[assignment]
    settings.horde.url = "https://example.test/"
    assert settings.horde.url == "https://example.test"
    with pytest.raises(ValidationError):
        settings.horde.poll_interval_s = 0.1
