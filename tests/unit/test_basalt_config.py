"""Basalt config file logic: validation matrix, load, discovery, edits and safe saves."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from basalt_worker.adapters import basalt_config
from basalt_worker.adapters.basalt_config import (
    BACKUP_KEEP,
    CONFIG_VERSION,
    ENTRY_ONLY_KEYS,
    MODEL_OPTION_KEYS,
    RUNNING_MAX,
    SERVER_KEYS,
    TOP_LEVEL_KEYS,
    BasaltConfig,
    ConfigConflictError,
    ConfigIssue,
    add_model,
    discover_configs,
    engine_keeps_stop,
    load,
    looks_like_api_key,
    relative_model_path,
    remove_model,
    save,
    scan_weights,
    set_entry_value,
    set_model_file,
    set_server_value,
    validate,
)

API_KEY_MESSAGE = "api-key cannot be in a config file; pass --api-key on the command line"
FAKE_KEY = "unused-not-a-real-key"


def valid_data(tmp_path: Path, *, model_file: bool = True) -> dict[str, Any]:
    """A config document that must validate to exactly no issues."""
    if model_file:
        (tmp_path / "model.basalt").write_bytes(b"weights")
    return {
        "version": 2,
        "server": {"port": 8080, "lazy": True, "more-samplers": "off"},
        "engine": {"max-context": 8192, "max-running": 2},
        "models": [{"model": "model.basalt", "alias": "main", "max-running": 1, "kv-pool": True}],
    }


def loaded_config(tmp_path: Path) -> BasaltConfig:
    """A config loaded from disk so save's conflict checks have a real reference hash."""
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(valid_data(tmp_path)), encoding="utf-8")
    return load(config_file)


def level_paths(issues: list[ConfigIssue], level: str) -> list[str]:
    """The paths of all issues at ``level``, for compact assertions."""
    return [issue.path for issue in issues if issue.level == level]


# --- pinned public constants -------------------------------------------------


def test_constant_tables_match_the_contract() -> None:
    assert CONFIG_VERSION == 2
    assert RUNNING_MAX == 64
    assert BACKUP_KEEP == 5
    assert sorted(ENTRY_ONLY_KEYS) == ["alias", "model"]
    assert sorted(MODEL_OPTION_KEYS) == [
        "answer-room",
        "fit-max-tokens",
        "frequency-penalty",
        "gpu",
        "gpu-mode",
        "gpu-share",
        "grammar",
        "idle-sleep",
        "idle-unload",
        "kv-pool",
        "max-running",
        "min-free-vram-mib",
        "min-p",
        "penalty-last-n",
        "presence-penalty",
        "reasoning-budget-tokens",
        "reasoning-effort",
        "repetition-penalty",
        "seed",
        "temperature",
        "thinking-loop-tokens",
        "top-k",
        "top-p",
        "video-max-tokens",
        "vision",
    ]
    assert sorted(SERVER_KEYS) == [
        "allowed-host",
        "cors-origin",
        "cost-cache-hit",
        "cost-cache-write",
        "cost-in",
        "cost-out",
        "debug",
        "force-call-on-reopen",
        "gbnf-grammar",
        "host",
        "image-dir",
        "image-remote-only",
        "image-url-host",
        "lazy",
        "max-payload-mib",
        "mock-engine",
        "model-cache-mib",
        "more-samplers",
        "open",
        "port",
        "request-lines",
        "script",
        "session-headers",
        "tokenizer",
        "totals-file",
    ]
    assert sorted(TOP_LEVEL_KEYS) == ["engine", "models", "server", "version"]


# --- looks_like_api_key --------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("api-key", True),
        ("APIKey", True),
        ("apikey", True),
        ("api_key", True),
        ("api-key-file", True),
        ("ApiKeyStore", True),
        ("apisecond", False),
        ("maxcontext", False),
        ("totals-file", False),
        ("cost-in", False),
        ("", False),
    ],
)
def test_looks_like_api_key_matches_lowercased_letters_only(key: str, expected: bool) -> None:
    assert looks_like_api_key(key) is expected


def test_looks_like_api_key_keeps_ascii_letters_only_like_basalt() -> None:
    assert looks_like_api_key("api-é-key") is True  # Basalt's own loader drops everything but a-z first
    assert looks_like_api_key("apiékey") is True
    assert looks_like_api_key("àpi-key") is False


# --- validation errors ---------------------------------------------------------


def test_api_key_like_keys_are_errors_in_every_section(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["apikey"] = FAKE_KEY
    data["server"]["APIKey"] = FAKE_KEY
    data["engine"]["api_key"] = FAKE_KEY
    data["models"][0]["api-key-file"] = FAKE_KEY
    issues = validate(data)
    assert level_paths(issues, "error") == ["apikey", "server.APIKey", "engine.api_key", "models[0].api-key-file"]
    assert all(issue.message == API_KEY_MESSAGE for issue in issues if issue.level == "error")
    assert level_paths(issues, "warning") == []


def test_missing_models_is_an_error(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    del data["models"]
    assert level_paths(validate(data), "error") == ["models"]


def test_non_list_models_is_an_error(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["models"] = {"model": "model.basalt"}
    assert level_paths(validate(data), "error") == ["models"]


def test_empty_models_is_an_error(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["models"] = []
    assert level_paths(validate(data), "error") == ["models"]


def test_non_object_model_entry_is_an_error(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["models"] = [{"model": "model.basalt"}, 3]
    assert level_paths(validate(data), "error") == ["models[1]"]


@pytest.mark.parametrize("bad_model", ["", 3, None])
def test_entry_model_must_be_a_non_empty_string(tmp_path: Path, bad_model: Any) -> None:
    data = valid_data(tmp_path)
    data["models"] = [{"model": bad_model}]
    assert level_paths(validate(data), "error") == ["models[0].model"]


def test_entry_without_model_key_is_an_error(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["models"] = [{"alias": "only-alias"}]
    assert level_paths(validate(data), "error") == ["models[0].model"]


def test_non_object_document_is_an_error() -> None:
    assert validate([1, 2]) == [ConfigIssue("error", "", "config must be a single JSON object")]


# --- validation warnings ---------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "message"),
    [
        (1, "Basalt requires a v2 config; this file says v1"),
        (3, "Basalt requires a v2 config; this file says v3"),
        ("2", "Basalt requires a v2 config; this file says '2'"),
        (True, "Basalt requires a v2 config; this file says True"),
    ],
)
def test_wrong_version_warns(tmp_path: Path, version: Any, message: str) -> None:
    data = valid_data(tmp_path)
    data["version"] = version
    assert validate(data) == [ConfigIssue("warning", "version", message)]


def test_missing_version_warns(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    del data["version"]
    assert validate(data) == [
        ConfigIssue("warning", "version", "Basalt requires a v2 config; this file has no version")
    ]


def test_valid_config_yields_no_issues(tmp_path: Path) -> None:
    assert validate(valid_data(tmp_path), config_path=tmp_path / "config.json") == []


def test_unknown_top_level_key_warns(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["unknown-thing"] = 1
    issues = validate(data)
    assert level_paths(issues, "warning") == ["unknown-thing"]


def test_unknown_server_key_warns(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["server"]["nosuch_thing"] = 1  # a "_" is never a Basalt flag name
    assert level_paths(validate(data), "warning") == ["server.nosuch_thing"]


def test_unknown_engine_key_warns(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["engine"]["MaxContext"] = 8192
    assert level_paths(validate(data), "warning") == ["engine.MaxContext"]


def test_unknown_entry_key_warns_on_underscore_style(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["models"][0]["top_p"] = 0.9
    assert level_paths(validate(data), "warning") == ["models[0].top_p"]


def test_plausible_engine_flags_are_not_warned(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["server"]["maxcontext"] = 4096
    data["engine"]["kv"] = "4g"
    data["models"][0]["spec"] = True
    assert validate(data, config_path=tmp_path / "config.json") == []


def test_cli_only_names_and_leading_dashes_are_warned(tmp_path: Path) -> None:
    data = valid_data(tmp_path)
    data["engine"]["config"] = "somewhere"
    data["server"]["totals-reset"] = True
    data["models"][0]["engine-bin"] = "engine"
    data["engine"]["--verbose"] = True
    assert level_paths(validate(data), "warning") == [
        "server.totals-reset",
        "engine.config",
        "engine.--verbose",
        "models[0].engine-bin",
    ]


@pytest.mark.parametrize("bad", [0, -1, 65, "2", True, 2.5, None])
@pytest.mark.parametrize("where", ["entry", "engine"])
def test_out_of_range_max_running_warns(tmp_path: Path, where: str, bad: Any) -> None:
    data = valid_data(tmp_path)
    if where == "entry":
        data["models"][0]["max-running"] = bad
        path = "models[0].max-running"
    else:
        data["engine"]["max-running"] = bad
        path = "engine.max-running"
    issues = validate(data)
    assert level_paths(issues, "warning") == [path]


@pytest.mark.parametrize("good", [1, 64])
def test_boundary_max_running_values_are_fine(tmp_path: Path, good: int) -> None:
    data = valid_data(tmp_path)
    data["models"][0]["max-running"] = good
    data["engine"]["max-running"] = good
    assert validate(data) == []


@pytest.mark.parametrize("bad", [0, 65536, "8080", True, None, 80.5])
def test_out_of_range_port_warns(tmp_path: Path, bad: Any) -> None:
    data = valid_data(tmp_path)
    data["server"]["port"] = bad
    assert level_paths(validate(data), "warning") == ["server.port"]


@pytest.mark.parametrize("good", [1, 65535, 8080])
def test_valid_port_is_fine(tmp_path: Path, good: int) -> None:
    data = valid_data(tmp_path)
    data["server"]["port"] = good
    assert validate(data) == []


@pytest.mark.parametrize("good", ["off", "dynamic", "cpu", 0, 3])
def test_documented_vision_values_are_fine(tmp_path: Path, good: Any) -> None:
    data = valid_data(tmp_path)
    data["models"][0]["vision"] = good
    assert validate(data) == []


@pytest.mark.parametrize("bad", ["yes", True, None, 1.5, "gpu0"])
def test_undocumented_vision_value_warns(tmp_path: Path, bad: Any) -> None:
    data = valid_data(tmp_path)
    data["models"][0]["vision"] = bad
    assert level_paths(validate(data), "warning") == ["models[0].vision"]


@pytest.mark.parametrize("bad", [0, -4, "8192", True, None, 1.5])
@pytest.mark.parametrize("where", ["entry", "engine"])
def test_non_positive_max_context_warns(tmp_path: Path, where: str, bad: Any) -> None:
    data = valid_data(tmp_path)
    if where == "entry":
        data["models"][0]["max-context"] = bad
        path = "models[0].max-context"
    else:
        data["engine"]["max-context"] = bad
        path = "engine.max-context"
    assert level_paths(validate(data), "warning") == [path]


@pytest.mark.parametrize("bad", ["maybe", True, None, "ON"])
def test_undocumented_more_samplers_value_warns(tmp_path: Path, bad: Any) -> None:
    data = valid_data(tmp_path)
    data["server"]["more-samplers"] = bad
    assert level_paths(validate(data), "warning") == ["server.more-samplers"]


@pytest.mark.parametrize("key", ["lazy", "open", "debug", "grammar"])
@pytest.mark.parametrize("bad", [1, "on", None])
def test_server_switch_keys_must_be_bools(tmp_path: Path, key: str, bad: Any) -> None:
    data = valid_data(tmp_path)
    data["server"][key] = bad
    assert level_paths(validate(data), "warning") == [f"server.{key}"]


@pytest.mark.parametrize("key", ["lazy", "open", "debug", "grammar"])
@pytest.mark.parametrize("good", [True, False])
def test_server_switch_keys_accept_bools(tmp_path: Path, key: str, good: bool) -> None:
    data = valid_data(tmp_path)
    data["server"][key] = good
    assert validate(data) == []


@pytest.mark.parametrize("key", ["kv-pool", "grammar", "fit-max-tokens"])
@pytest.mark.parametrize("bad", [1, "on", None])
def test_entry_switch_keys_must_be_bools(tmp_path: Path, key: str, bad: Any) -> None:
    data = valid_data(tmp_path)
    data["models"][0][key] = bad
    assert level_paths(validate(data), "warning") == [f"models[0].{key}"]


def test_missing_model_file_warns_only_with_config_path(tmp_path: Path) -> None:
    data = valid_data(tmp_path, model_file=False)
    assert validate(data) == []
    issues = validate(data, config_path=tmp_path / "config.json")
    assert issues == [ConfigIssue("warning", "models[0].model", "model file not found: model.basalt")]


def test_model_path_with_tilde_is_never_checked(tmp_path: Path) -> None:
    data = valid_data(tmp_path, model_file=False)
    data["models"][0]["model"] = "~/.basalt/weights.basalt"
    assert validate(data, config_path=tmp_path / "config.json") == []


# --- BasaltConfig ---------------------------------------------------------------


def test_entries_is_empty_unless_models_is_a_list_of_objects() -> None:
    assert BasaltConfig(Path("config.json"), {}, "hash").entries == []
    assert BasaltConfig(Path("config.json"), {"models": 3}, "hash").entries == []
    assert BasaltConfig(Path("config.json"), {"models": [{"model": "a"}, 3]}, "hash").entries == []
    entries = BasaltConfig(Path("config.json"), {"models": [{"model": "a"}]}, "hash").entries
    assert entries == [{"model": "a"}]


def test_effective_prefers_entry_then_engine_block_then_none() -> None:
    data = {"engine": {"max-running": 4, "temperature": 0.7}, "models": [{"model": "a", "max-running": 1}]}
    config = BasaltConfig(Path("config.json"), data, "hash")
    assert config.effective(0, "max-running") == 1
    assert config.effective(0, "temperature") == 0.7
    assert config.effective(0, "kv-pool") is None
    assert config.effective(9, "temperature") == 0.7  # a bad index falls back to the engine block


def test_to_json_is_two_space_json_with_unicode_and_trailing_newline() -> None:
    data = {"version": 2, "models": [{"model": "ü.basalt"}]}
    config = BasaltConfig(Path("config.json"), data, "hash")
    rendered = config.to_json()
    assert rendered == json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    assert rendered.endswith("\n") and not rendered.endswith("\n\n")
    assert '"model": "ü.basalt"' in rendered  # 2-space indent and unicode kept as-is


# --- load -------------------------------------------------------------------------


def test_load_parses_data_and_computes_loaded_hash(tmp_path: Path) -> None:
    text = json.dumps(valid_data(tmp_path))
    config_file = tmp_path / "config.json"
    config_file.write_text(text, encoding="utf-8")
    config = load(config_file)
    assert config.path == config_file
    assert config.data == json.loads(text)
    assert config.loaded_hash == hashlib.sha256(config_file.read_bytes()).hexdigest()
    assert config.issues == []


def test_load_invalid_json_yields_empty_document_and_one_error(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_text("{oops", encoding="utf-8")
    config = load(config_file)
    assert config.data == {}
    assert len(config.issues) == 1
    assert config.issues[0].level == "error"
    assert config.issues[0].path == ""


def test_load_non_object_json_yields_empty_document_and_one_error(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_text("[1, 2]", encoding="utf-8")
    config = load(config_file)
    assert config.data == {}
    assert config.issues == [ConfigIssue("error", "", "config must be a single JSON object")]


def test_load_raises_oserror_for_unreadable_file(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        load(tmp_path / "gone.json")


def test_load_validates_against_its_own_path(tmp_path: Path) -> None:
    data = valid_data(tmp_path, model_file=False)
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(data), encoding="utf-8")
    config = load(config_file)
    assert level_paths(config.issues, "warning") == ["models[0].model"]


# --- discover_configs ----------------------------------------------------------------


def test_discover_configs_lists_json_files_sorted_by_name(tmp_path: Path) -> None:
    (tmp_path / "b.json").write_text("{}", encoding="utf-8")
    (tmp_path / "a.json").write_text("{}", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("{}", encoding="utf-8")
    (tmp_path / "config.json.bak-20200101-000000").write_text("{}", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "n.json").write_text("{}", encoding="utf-8")
    flat = discover_configs([tmp_path])
    assert [path.name for path in flat] == ["a.json", "b.json"]
    nested = discover_configs([tmp_path], recursive=True)
    assert [path.name for path in nested] == ["a.json", "b.json", "n.json"]


def test_discover_configs_skips_missing_directories(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text("{}", encoding="utf-8")
    found = discover_configs([tmp_path / "gone", tmp_path])
    assert [path.name for path in found] == ["a.json"]


# --- relative_model_path and edits ------------------------------------------------------


def test_relative_model_path_is_posix_relative_inside_the_config_tree(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    (tmp_path / "sub").mkdir()
    assert relative_model_path(config_file, tmp_path / "sub" / "m.basalt") == "sub/m.basalt"
    assert relative_model_path(config_file, "m.basalt") == "m.basalt"


def test_relative_model_path_is_absolute_outside_the_config_tree(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    weights = tmp_path / "weights" / "m.basalt"
    stored = relative_model_path(cfg_dir / "config.json", weights)
    assert Path(stored) == weights
    escaped = relative_model_path(cfg_dir / "config.json", "../weights/m.basalt")
    assert Path(escaped).resolve() == weights.resolve()


def test_set_server_value_sets_and_creates_the_section() -> None:
    config = BasaltConfig(Path("config.json"), {"version": 2}, "hash")
    set_server_value(config, "port", 8080)
    assert config.data["server"] == {"port": 8080}


def test_set_server_value_refuses_to_replace_a_non_object_server() -> None:
    config = BasaltConfig(Path("config.json"), {"server": 3}, "hash")
    with pytest.raises(TypeError):
        set_server_value(config, "port", 1)
    assert config.data["server"] == 3


def test_set_entry_value_sets_the_key_and_rejects_bad_indexes() -> None:
    config = BasaltConfig(Path("config.json"), {"models": [{"model": "a"}]}, "hash")
    set_entry_value(config, 0, "alias", "a")
    assert config.data["models"][0]["alias"] == "a"
    with pytest.raises(IndexError):
        set_entry_value(config, 5, "alias", "x")


def test_add_model_appends_and_returns_the_new_index(tmp_path: Path) -> None:
    config = BasaltConfig(tmp_path / "config.json", {"models": [{"model": "a.basalt"}]}, "hash")
    assert add_model(config, tmp_path / "sub" / "b.basalt", alias="bee") == 1
    assert config.data["models"][1] == {"model": "sub/b.basalt", "alias": "bee"}
    assert add_model(config, "c.basalt") == 2
    assert config.data["models"][2]["model"] == "c.basalt"


def test_remove_model_deletes_and_rejects_bad_indexes() -> None:
    config = BasaltConfig(Path("config.json"), {"models": [{"model": "a"}, {"model": "b"}]}, "hash")
    remove_model(config, 0)
    assert config.data["models"] == [{"model": "b"}]
    with pytest.raises(IndexError):
        remove_model(config, 5)


def test_set_model_file_stores_relative_inside_and_absolute_outside(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "weights").mkdir()
    config = BasaltConfig(cfg_dir / "config.json", {"models": [{"model": "old.basalt"}]}, "hash")
    set_model_file(config, 0, cfg_dir / "weights" / "m.basalt")
    stored = config.data["models"][0]["model"]
    assert stored == "weights/m.basalt"
    assert "\\" not in stored
    outside = tmp_path / "elsewhere" / "m.basalt"
    set_model_file(config, 0, outside)
    assert Path(config.data["models"][0]["model"]) == outside


# --- save ---------------------------------------------------------------------------------


def test_save_writes_two_space_json_with_trailing_newline(tmp_path: Path) -> None:
    config = loaded_config(tmp_path)
    set_server_value(config, "port", 9999)
    result = save(config)
    assert result == config.path
    text = config.path.read_text(encoding="utf-8")
    assert text == config.to_json()
    assert text.endswith("\n") and not text.endswith("\n\n")
    assert '\n  "version": 2,' in text
    assert "\r\n" not in text  # written verbatim, no Windows newline translation


def test_save_updates_loaded_hash_so_an_immediate_second_save_is_allowed(tmp_path: Path) -> None:
    config = loaded_config(tmp_path)
    save(config)
    save(config)  # must not raise ConfigConflictError
    assert config.loaded_hash == hashlib.sha256(config.path.read_bytes()).hexdigest()


def test_save_backs_up_previous_content(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    original = json.dumps(valid_data(tmp_path))
    config_file.write_text(original, encoding="utf-8")
    config = load(config_file)
    set_server_value(config, "port", 1234)
    save(config)
    backups = list(tmp_path.glob("config.json.bak-*"))
    assert len(backups) == 1
    assert re.fullmatch(r"config\.json\.bak-\d{8}-\d{6}", backups[0].name), backups[0].name
    assert backups[0].read_text(encoding="utf-8") == original
    assert json.loads(config_file.read_text(encoding="utf-8"))["server"]["port"] == 1234


def test_save_rotates_backups_to_the_last_five(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(valid_data(tmp_path)), encoding="utf-8")
    for day in range(1, 7):
        (tmp_path / f"config.json.bak-2020010{day}-000000").write_text("old", encoding="utf-8")
    config = load(config_file)
    set_server_value(config, "port", 1234)
    save(config)
    names = [path.name for path in sorted(tmp_path.glob("config.json.bak-*"))]
    assert len(names) == BACKUP_KEEP
    assert "config.json.bak-20200101-000000" not in names
    assert "config.json.bak-20200102-000000" not in names
    assert names[-1] != "config.json.bak-20200106-000000"  # the newest backup is today's


def test_save_refuses_to_overwrite_a_file_changed_on_disk_and_writes_nothing(tmp_path: Path) -> None:
    config = loaded_config(tmp_path)
    set_server_value(config, "port", 9999)
    config.path.write_text('{"version": 2, "edited": "externally"}', encoding="utf-8")
    with pytest.raises(ConfigConflictError):
        save(config)
    assert json.loads(config.path.read_text(encoding="utf-8"))["edited"] == "externally"
    assert list(tmp_path.glob("config.json.bak-*")) == []


def test_save_to_another_path_never_conflicts_and_makes_no_backup(tmp_path: Path) -> None:
    config = loaded_config(tmp_path)
    original = config.path
    set_server_value(config, "port", 9999)
    original.write_text("changed externally", encoding="utf-8")
    other = tmp_path / "other.json"
    result = save(config, path=other)
    assert result == other
    assert json.loads(other.read_text(encoding="utf-8")) == config.data
    assert original.read_text(encoding="utf-8") == "changed externally"  # the old file is left alone
    assert list(tmp_path.glob("other.json.bak-*")) == []
    assert config.path == other  # the document now lives in the new file ...
    save(config)  # ... so the next plain save writes there, without a false "changed on disk" conflict
    assert json.loads(other.read_text(encoding="utf-8"))["server"]["port"] == 9999
    assert config.loaded_hash == hashlib.sha256(other.read_bytes()).hexdigest()


def test_save_as_over_an_existing_file_backs_it_up_first(tmp_path: Path) -> None:
    config = loaded_config(tmp_path)
    other = tmp_path / "other.json"
    other.write_text('{"kept": "previous content"}', encoding="utf-8")
    save(config, path=other)
    backups = list(tmp_path.glob("other.json.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == '{"kept": "previous content"}'
    assert json.loads(other.read_text(encoding="utf-8")) == config.data


def _config_with_relative_paths(tmp_path: Path) -> tuple[Path, list[str]]:
    """A config in ``<tmp>/old`` whose ``model``/``tokenizer``/``image-dir`` are relative to it; the original files."""
    old_dir = tmp_path / "old"
    (old_dir / "weights").mkdir(parents=True)
    (old_dir / "tok").mkdir()
    (old_dir / "imgs").mkdir()
    for name in ("old/weights/m.basalt", "outside.basalt", "elsewhere.basalt"):
        (tmp_path / name).write_bytes(b"w")
    document = {
        "version": 2,
        "server": {"tokenizer": "tok", "image-dir": ["imgs", str(tmp_path / "imgs-abs")]},
        "models": [
            {"model": "weights/m.basalt"},
            {"model": "../outside.basalt"},
            {"model": str(tmp_path / "elsewhere.basalt")},
            {"model": "~/models/home.basalt"},
        ],
    }
    (old_dir / "config.json").write_text(json.dumps(document), encoding="utf-8")
    return old_dir / "config.json", [
        "weights/m.basalt",
        "../outside.basalt",
        str(tmp_path / "elsewhere.basalt"),
        "~/models/home.basalt",
    ]


def test_save_as_into_a_parent_directory_keeps_relative_paths_relative(tmp_path: Path) -> None:
    config_file, _originals = _config_with_relative_paths(tmp_path)
    config = load(config_file)
    target = tmp_path / "config.json"

    save(config, path=target)

    stored = json.loads(target.read_text(encoding="utf-8"))
    assert [entry["model"] for entry in stored["models"]] == [
        "old/weights/m.basalt",  # re-based: the same file, read from the new directory
        "outside.basalt",
        str(tmp_path / "elsewhere.basalt"),  # absolute paths are left as typed
        "~/models/home.basalt",  # so are ~ paths
    ]
    assert stored["server"]["tokenizer"] == "old/tok"
    assert stored["server"]["image-dir"] == ["old/imgs", str(tmp_path / "imgs-abs")]
    assert config.path == target
    assert config.data["models"][0]["model"] == "old/weights/m.basalt"  # the document moved with the file
    assert [entry["model"] for entry in json.loads(config_file.read_text(encoding="utf-8"))["models"]] == _originals


def test_save_as_into_a_sibling_directory_stores_paths_that_still_resolve(tmp_path: Path) -> None:
    config_file, originals = _config_with_relative_paths(tmp_path)
    config = load(config_file)
    new_dir = tmp_path / "new"
    new_dir.mkdir()

    save(config, path=new_dir / "config.json")

    stored = json.loads((new_dir / "config.json").read_text(encoding="utf-8"))
    models = [entry["model"] for entry in stored["models"]]
    assert Path(models[0]).is_absolute()  # outside the new directory's tree: only an absolute path keeps working
    for stored_path, original in zip(models[:3], originals[:3], strict=True):
        assert (new_dir / stored_path).resolve() == (tmp_path / "old" / original).resolve()
    assert models[3] == "~/models/home.basalt"
    assert (new_dir / stored["server"]["tokenizer"]).resolve() == (tmp_path / "old" / "tok").resolve()
    image_dirs = stored["server"]["image-dir"]
    assert (new_dir / image_dirs[0]).resolve() == (tmp_path / "old" / "imgs").resolve()
    assert image_dirs[1] == str(tmp_path / "imgs-abs")


def test_a_failed_save_as_leaves_the_document_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_file, _originals = _config_with_relative_paths(tmp_path)
    config = load(config_file)
    before = copy.deepcopy(config.data)
    new_dir = tmp_path / "new"
    new_dir.mkdir()

    def refuse(target: Path, text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(basalt_config, "_atomic_write", refuse)
    with pytest.raises(OSError, match="disk full"):
        save(config, path=new_dir / "config.json")
    assert config.path == config_file
    assert config.data == before  # not re-based, not moved
    assert not (new_dir / "config.json").exists()


def test_two_saves_within_a_second_keep_distinct_backups(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    original = json.dumps(valid_data(tmp_path))
    config_file.write_text(original, encoding="utf-8")
    config = load(config_file)
    set_server_value(config, "port", 1111)
    save(config)
    first_saved = config_file.read_text(encoding="utf-8")
    set_server_value(config, "port", 2222)
    save(config)
    backups = sorted(tmp_path.glob("config.json.bak-*"), key=lambda path: path.name)
    assert len(backups) == 2
    assert backups[0].read_text(encoding="utf-8") == original  # the pre-save original survived the second save
    assert backups[1].read_text(encoding="utf-8") == first_saved


def test_save_is_atomic_and_leaves_no_temp_file(tmp_path: Path) -> None:
    config = loaded_config(tmp_path)
    save(config)
    leftovers = [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp")]
    assert leftovers == []
    assert config.path.exists()


# --- scan_weights ---------------------------------------------------------------------------


def test_scan_weights_finds_basalt_files_with_size_and_mtime(tmp_path: Path) -> None:
    weights = tmp_path / "weights"
    weights.mkdir()
    top = weights / "a.basalt"
    top.write_bytes(b"12345")
    os.utime(top, (1234567890, 1234567890))
    (weights / "b.txt").write_bytes(b"x")
    (weights / "notes.basalt.txt").write_bytes(b"x")
    deep = weights / "deep"
    deep.mkdir()
    (deep / "n.basalt").write_bytes(b"y")
    found = scan_weights([weights])
    assert [weight.path.name for weight in found] == ["a.basalt", "n.basalt"]  # sorted by path
    assert found[0].size == 5
    assert found[0].mtime == pytest.approx(1234567890)
    flat = scan_weights([weights], recursive=False)
    assert [weight.path.name for weight in flat] == ["a.basalt"]


def test_scan_weights_skips_missing_directories(tmp_path: Path) -> None:
    (tmp_path / "a.basalt").write_bytes(b"x")
    found = scan_weights([tmp_path / "gone", tmp_path])
    assert [weight.path.name for weight in found] == ["a.basalt"]


# --- engine_keeps_stop ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.122.1-basalt-raw", True),
        ("1.122.0", True),
        ("1.123.0-basalt-raw", True),
        ("2.0.0", True),
        ("1.122", True),
        ("1.121.9-basalt-raw", False),
        ("1.121", False),
        ("0.9.9", False),
        ("v1.122.1-basalt-raw", False),
        ("garbage", False),
        ("", False),
        (None, False),
    ],
)
def test_engine_keeps_stop_table(version: str | None, expected: bool) -> None:
    assert engine_keeps_stop(version) is expected
