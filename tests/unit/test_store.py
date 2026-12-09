"""Unit tests for the TOML store: creation, round trips, atomic writes, error messages and secret masking."""

from __future__ import annotations

import os

import pytest

from basalt_worker.config import paths, store
from basalt_worker.config.settings import Settings


def test_first_load_writes_defaults_and_second_load_keeps_worker_name(tmp_path) -> None:
    """A missing settings file is created with defaults so the random worker name sticks."""
    first = store.load_settings(tmp_path)
    assert paths.settings_path(tmp_path).exists()
    second = store.load_settings(tmp_path)
    assert second.worker.name == first.worker.name
    assert second == first


def test_round_trip_preserves_every_section(tmp_path) -> None:
    """Saving and loading keeps every field of every section."""
    original = Settings(
        horde={
            "url": "https://horde.example.test/",
            "poll_interval_s": 2.5,
            "monitor_interval_s": 25.0,
            "models_refresh_interval_s": 60.0,
        },
        worker={
            "name": "RoundTrip-0007",
            "sampler_policy": "strict",
            "prompt_thinking": "on",
            "auto_think_off": False,
            "stop_drain_timeout_s": 10.0,
            "exit_drain_timeout_s": 5.0,
            "maintenance_on_stop": False,
            "maintenance_message": "back soon",
            "fault_guard_auto_pause": True,
        },
        engine={
            "mode": "managed",
            "url": "http://127.0.0.1:9999",
            "binary": "basalt",
            "python": "python3",
            "config_dirs": ["cfg"],
            "model_dirs": ["models"],
            "active_config": "main.json",
            "more_samplers": False,
            "auto_restart": False,
            "start_timeout_s": 30.0,
        },
        card={
            "model_name": "glm-5",
            "max_length": 2048,
            "max_context_length": 32768,
            "threads": 4,
            "nsfw": True,
            "require_upfront_kudos": True,
            "prompt_jobs": False,
            "chat_jobs": False,
            "chat_features": ["seed", "vision"],
            "image_transports": ["url"],
            "tools_max_temperature": 0.5,
            "priority_usernames": ["alice"],
            "vision": "on",
            "prompt_overflow_refused": "off",
        },
        adapters={"target": "Mistral", "extra_dirs": ["extra"]},
        ui={"log_level": "DEBUG", "show_prompts": True},
    )
    assert store.save_settings(original, tmp_path) == paths.settings_path(tmp_path)
    assert store.load_settings(tmp_path) == original


def test_none_overrides_are_omitted_from_toml_and_read_back_as_none(tmp_path) -> None:
    """Optional ("auto") overrides never appear in the file and come back as None."""
    original = Settings(card={"model_name": None, "max_length": None, "nsfw": True})
    store.save_settings(original, tmp_path)
    raw = paths.settings_path(tmp_path).read_text(encoding="utf-8")
    assert "model_name" not in raw
    assert "max_length" not in raw
    loaded = store.load_settings(tmp_path)
    assert loaded.card.model_name is None
    assert loaded.card.max_length is None
    assert loaded.card.nsfw is True


def test_unknown_top_level_key_is_named_in_the_error(tmp_path) -> None:
    """An unknown top-level key fails with a message naming the key and the file."""
    paths.settings_path(tmp_path).write_text("budget = 3\n", encoding="utf-8")
    with pytest.raises(store.SettingsError) as exc_info:
        store.load_settings(tmp_path)
    assert "budget" in str(exc_info.value)
    assert "settings.toml" in str(exc_info.value)


def test_unknown_section_key_is_named_with_its_path(tmp_path) -> None:
    """An unknown key inside a section is reported with its dotted key path."""
    paths.settings_path(tmp_path).write_text("[horde]\nbogus = 1\n", encoding="utf-8")
    with pytest.raises(store.SettingsError) as exc_info:
        store.load_settings(tmp_path)
    assert "horde.bogus" in str(exc_info.value)


def test_bridge_agent_key_in_the_settings_file_is_rejected_with_a_hint(tmp_path) -> None:
    """A settings file trying to set the bridge agent is rejected, naming the key (G3)."""
    paths.settings_path(tmp_path).write_text('bridge_agent = "impersonate"\n', encoding="utf-8")
    with pytest.raises(store.SettingsError) as exc_info:
        store.load_settings(tmp_path)
    message = str(exc_info.value)
    assert "bridge_agent" in message
    assert "secrets.toml" in message


def test_out_of_range_value_in_the_file_is_named(tmp_path) -> None:
    """A range violation inside the file is reported as SettingsError naming the key path."""
    paths.settings_path(tmp_path).write_text("[horde]\npoll_interval_s = 0.5\n", encoding="utf-8")
    with pytest.raises(store.SettingsError) as exc_info:
        store.load_settings(tmp_path)
    assert "horde.poll_interval_s" in str(exc_info.value)


def test_invalid_toml_is_reported_as_settings_error(tmp_path) -> None:
    """Unparseable TOML fails with a message naming the file, not a raw exception."""
    paths.settings_path(tmp_path).write_text("[unclosed\n", encoding="utf-8")
    with pytest.raises(store.SettingsError) as exc_info:
        store.load_settings(tmp_path)
    assert "settings.toml" in str(exc_info.value)


def test_save_is_atomic_and_overwrites(tmp_path) -> None:
    """A save leaves no temp file behind and a second save replaces the first content."""
    store.save_settings(Settings(worker={"name": "FirstWorker-1111"}), tmp_path)
    store.save_settings(Settings(worker={"name": "SecondWorker-2222"}), tmp_path)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["settings.toml"]
    assert store.load_settings(tmp_path).worker.name == "SecondWorker-2222"


def test_secrets_round_trip(tmp_path) -> None:
    """Secrets survive a save/load cycle and unset keys stay unset."""
    secrets = store.Secrets(horde_api_key="fake-key-0000", basalt_api_key=None)
    assert store.save_secrets(secrets, tmp_path) == paths.secrets_path(tmp_path)
    raw = paths.secrets_path(tmp_path).read_text(encoding="utf-8")
    assert "horde_api_key" in raw
    assert "basalt_api_key" not in raw  # unset keys are omitted
    assert store.load_secrets(tmp_path) == secrets


def test_masked_forms_never_show_a_key() -> None:
    """masked(), repr() and str() only ever show the masked form of a key (G2)."""
    secrets = store.Secrets(horde_api_key="fake-key-0000")
    assert secrets.masked("horde_api_key") == "****0000"
    assert secrets.masked("basalt_api_key") == "(unset)"
    assert "****0000" in repr(secrets)
    assert "fake-key-0000" not in repr(secrets)
    assert "fake-key-0000" not in str(secrets)


def test_masking_survives_a_file_round_trip(tmp_path) -> None:
    """A loaded Secrets object masks just like a fresh one."""
    store.save_secrets(store.Secrets(horde_api_key="fake-key-0000"), tmp_path)
    assert "fake-key-0000" not in repr(store.load_secrets(tmp_path))


def test_environment_variable_wins_over_the_file(tmp_path, monkeypatch) -> None:
    """HORDE_API_KEY / BASALT_API_KEY override the file; an unset environment falls back to it."""
    store.save_secrets(store.Secrets(horde_api_key="fake-file-key", basalt_api_key="fake-file-basalt"), tmp_path)
    secrets = store.load_secrets(tmp_path)
    assert store.resolve_horde_key(secrets, {"HORDE_API_KEY": "fake-env-key"}) == "fake-env-key"
    assert store.resolve_horde_key(secrets, {}) == "fake-file-key"
    assert store.resolve_basalt_key(secrets, {"BASALT_API_KEY": "fake-env-basalt"}) == "fake-env-basalt"
    assert store.resolve_basalt_key(secrets, {}) == "fake-file-basalt"
    monkeypatch.setenv("HORDE_API_KEY", "fake-process-env")
    assert store.resolve_horde_key(secrets) == "fake-process-env"


def test_unknown_secret_key_is_rejected(tmp_path) -> None:
    """secrets.toml accepts only the two documented keys."""
    paths.secrets_path(tmp_path).write_text('other = "x"\n', encoding="utf-8")
    with pytest.raises(store.SettingsError) as exc_info:
        store.load_secrets(tmp_path)
    assert "other" in str(exc_info.value)
    assert "secrets.toml" in str(exc_info.value)


def test_non_string_secret_value_is_rejected(tmp_path) -> None:
    """A secret value must be a string."""
    paths.secrets_path(tmp_path).write_text("horde_api_key = 5\n", encoding="utf-8")
    with pytest.raises(store.SettingsError) as exc_info:
        store.load_secrets(tmp_path)
    assert "horde_api_key" in str(exc_info.value)


def test_missing_secrets_file_yields_empty_secrets(tmp_path) -> None:
    """Without a secrets file the worker is simply unconfigured, not broken."""
    assert store.load_secrets(tmp_path) == store.Secrets()


def test_config_dir_environment_variable_redirects_the_store(tmp_path, monkeypatch) -> None:
    """BASALT_WORKER_CONFIG_DIR moves the whole store; the original directory stays untouched."""
    redirected = tmp_path / "redirected"
    monkeypatch.setenv(paths.CONFIG_DIR_ENV, str(redirected))
    settings = store.load_settings()
    assert paths.settings_path(redirected).exists()
    assert store.load_settings().worker.name == settings.worker.name
    assert not paths.settings_path(tmp_path).exists()


def test_relative_config_dir_environment_variable_is_rejected(tmp_path, monkeypatch) -> None:
    """A relative BASALT_WORKER_CONFIG_DIR would depend on the working directory, so it is refused."""
    monkeypatch.setenv(paths.CONFIG_DIR_ENV, "relative/path")
    with pytest.raises(ValueError, match="BASALT_WORKER_CONFIG_DIR"):
        store.load_settings()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file mode")
def test_secrets_file_is_owner_only_on_posix(tmp_path) -> None:
    """On POSIX the secrets file carries mode 0600 (plan D10)."""
    path = store.save_secrets(store.Secrets(horde_api_key="fake-key-0000"), tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600
