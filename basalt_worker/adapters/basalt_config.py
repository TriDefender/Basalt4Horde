"""Basalt engine config files: validation, loading, editing and safe saving.

A Basalt config is ONE JSON object ``{"version": 2, "server": {...},
"engine": {...}, "models": [{"model": FILE, ...}, ...]}``. Keys are Basalt
command-line flag names without leading dashes, switches are ``true`` and
``model`` paths are relative to the config file. An API key may never be
stored in a file. Basalt itself is the final judge at start-up, so
:func:`validate` is lenient by design: it warns (helps the user) about
unknown key names, other versions and values outside documented ranges, and
reports level-``"error"`` issues only for the safety rules. The edit helpers
and :func:`save` never destroy the user's file: saves are atomic, keep
timestamped backups (oldest rotated away) and refuse to overwrite a file
that changed on disk since it was loaded (G12).
"""

from __future__ import annotations

import copy
import datetime
import glob
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_VERSION = 2

ENTRY_ONLY_KEYS: frozenset[str] = frozenset({"model", "alias"})

MODEL_OPTION_KEYS: frozenset[str] = frozenset(
    {
        "gpu",
        "gpu-mode",
        "gpu-share",
        "vision",
        "max-running",
        "kv-pool",
        "idle-sleep",
        "idle-unload",
        "min-free-vram-mib",
        "fit-max-tokens",
        "grammar",
        "reasoning-effort",
        "reasoning-budget-tokens",
        "thinking-loop-tokens",
        "answer-room",
        "temperature",
        "top-p",
        "top-k",
        "min-p",
        "presence-penalty",
        "frequency-penalty",
        "repetition-penalty",
        "penalty-last-n",
        "seed",
        "video-max-tokens",
    }
)

SERVER_KEYS: frozenset[str] = frozenset(
    {
        "host",
        "port",
        "allowed-host",
        "cors-origin",
        "image-url-host",
        "image-dir",
        "image-remote-only",
        "max-payload-mib",
        "model-cache-mib",
        "lazy",
        "open",
        "debug",
        "request-lines",
        "more-samplers",
        "gbnf-grammar",
        "session-headers",
        "force-call-on-reopen",
        "totals-file",
        "cost-in",
        "cost-out",
        "cost-cache-write",
        "cost-cache-hit",
        "mock-engine",
        "script",
        "tokenizer",
    }
)

TOP_LEVEL_KEYS: frozenset[str] = frozenset({"version", "server", "engine", "models"})

#: The keys whose values Basalt resolves relative to the config file (``model`` on an entry,
#: ``tokenizer`` and ``image-dir`` in ``server``): they must be re-based when a document is saved
#: into another directory.
CONFIG_RELATIVE_KEYS: frozenset[str] = frozenset({"model", "tokenizer", "image-dir"})

RUNNING_MAX = 64

BACKUP_KEEP = 5

#: The safety message for every api-key-shaped key; the key belongs on the command line only.
_API_KEY_MESSAGE = "api-key cannot be in a config file; pass --api-key on the command line"

#: Basalt names that only exist as command-line flags, never as config keys.
_CLI_ONLY_FLAGS: frozenset[str] = frozenset({"config", "engine-bin", "api-key", "api-key-file", "totals-reset"})

#: The documented ``vision`` string values; an int selects a GPU by index.
_VISION_VALUES: frozenset[str] = frozenset({"off", "dynamic", "cpu"})

#: A well-formed flag name: lower-case letters, digits and hyphens only.
_PLAUSIBLE_FLAG = re.compile(r"[a-z0-9-]+\Z")

#: ``trim_stop`` (the engine keeps the stop string that ended a generation) exists since 1.122.
_KEEP_STOP_MIN_VERSION = (1, 122)

_VERSION_PREFIX = re.compile(r"(\d+)\.(\d+)")


@dataclass(frozen=True)
class ConfigIssue:
    """One finding about a config document.

    ``level`` is ``"error"`` (a safety rule the bridge enforces) or
    ``"warning"`` (help for the user; Basalt stays the final judge).
    ``path`` locates the finding, e.g. ``"models[0].max-running"``,
    ``"server"`` or ``""`` for the whole document.
    """

    level: str
    path: str
    message: str


@dataclass
class WeightFile:
    """One ``*.basalt`` weights file found by :func:`scan_weights`."""

    path: Path
    size: int
    mtime: float


@dataclass
class BasaltConfig:
    """A loaded config document plus what is needed to edit and save it safely.

    ``loaded_hash`` is the sha256 hex of the file bytes at load time; it is
    the reference :func:`save` uses to refuse overwriting an external edit
    (G12). ``issues`` holds the findings :func:`validate` produced for the
    loaded document.
    """

    path: Path
    data: dict[str, Any]
    loaded_hash: str
    issues: list[ConfigIssue] = field(default_factory=list)

    @property
    def entries(self) -> list[dict[str, Any]]:
        """``data["models"]`` when it is a list of objects, else ``[]``.

        The returned list IS the document's list, so edits through it change
        ``data``.
        """
        models = self.data.get("models")
        if isinstance(models, list) and all(isinstance(entry, dict) for entry in models):
            return models
        return []

    def effective(self, index: int, key: str) -> Any:
        """The value a model option has for entry ``index``.

        Model options may live on the entry or in the top-level ``engine``
        block (the entry wins); ``None`` when neither defines ``key``.
        """
        entries = self.entries
        if 0 <= index < len(entries) and key in entries[index]:
            return entries[index][key]
        engine = self.data.get("engine")
        if isinstance(engine, dict) and key in engine:
            return engine[key]
        return None

    def to_json(self) -> str:
        """The document as Basalt-style JSON: 2-space indent, unicode kept, one trailing newline."""
        return _to_json(self.data)


def _to_json(data: Mapping[str, Any]) -> str:
    """Basalt-style JSON text for a config document: 2-space indent, unicode kept, one trailing newline."""
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


class ConfigConflictError(Exception):
    """The config file changed on disk since it was loaded; nothing was written."""


def looks_like_api_key(key: str) -> bool:
    """True when ``key`` is API-key-shaped by Basalt's own rule: its a-z letters (lower-cased) start with ``apikey``.

    Matches ``api-key``, ``APIKey``, ``api_key`` and ``api-key-file`` alike: everything but
    a-z is ignored first, exactly as Basalt's config loader does when it refuses a key
    inside a config file.
    """
    return re.sub(r"[^a-z]", "", key.lower()).startswith("apikey")


def validate(data: Mapping[str, Any], *, config_path: Path | None = None) -> list[ConfigIssue]:
    """Check one config document and return its findings.

    Errors mark the safety rules only: api-key-shaped keys anywhere, a
    missing, non-list, empty or non-object-bearing ``models`` list and model
    entries without a non-empty string ``model``. Everything else — unknown
    key names, a version other than 2, values outside documented ranges, a
    weights file that does not exist — is a warning, because Basalt is the
    final judge at start-up and its own message is shown verbatim elsewhere.
    ``config_path`` enables the weights-file existence check (``model``
    paths are relative to the config file); a path starting with ``~`` is
    never checked.
    """
    if not isinstance(data, Mapping):
        return [ConfigIssue("error", "", "config must be a single JSON object")]
    issues: list[ConfigIssue] = []
    for key in data:
        if looks_like_api_key(key):
            issues.append(ConfigIssue("error", key, _API_KEY_MESSAGE))
    _check_version(data, issues)
    for key in data:
        if key not in TOP_LEVEL_KEYS and not looks_like_api_key(key):
            issues.append(ConfigIssue("warning", key, f"unknown top-level key {key!r}"))
    server = _section_object(data, "server", issues)
    if server is not None:
        _check_server_keys(server, issues)
    engine = _section_object(data, "engine", issues)
    if engine is not None:
        _check_engine_keys(engine, issues)
    _check_models(data, config_path, issues)
    return issues


def validate_for_save(data: Mapping[str, Any]) -> list[ConfigIssue]:
    """Reject schema violations before writing; weight availability is a runtime concern."""
    return [ConfigIssue("error", issue.path, issue.message) for issue in validate(data)]


def load(path: Path) -> BasaltConfig:
    """Read, hash and validate the config file at ``path``.

    Invalid JSON, non-UTF-8 bytes or a non-object document produce an empty
    document plus a single ``error`` issue instead of an exception (content
    problems are shown to the user, not thrown); ``OSError`` still propagates
    for a genuinely unreadable file.
    """
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return BasaltConfig(path, {}, digest, [ConfigIssue("error", "", "config file is not valid UTF-8")])
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return BasaltConfig(path, {}, digest, [ConfigIssue("error", "", f"config file is not valid JSON: {exc.msg}")])
    if not isinstance(data, dict):
        return BasaltConfig(path, {}, digest, [ConfigIssue("error", "", "config must be a single JSON object")])
    return BasaltConfig(path, data, digest, validate(data, config_path=path))


def config_fit_max_tokens(config_path: Path | None) -> bool | None:
    """Whether a Basalt config turns ``fit-max-tokens`` on for every model entry.

    The card may only withdraw ``prompt_overflow_refused`` on a config that answers this for all
    of its models: ``True`` when every entry has it on, ``False`` when every entry has it off,
    ``None`` when the entries differ, the value is not a switch, or the config cannot be read.
    """
    if config_path is None or not config_path.is_file():
        return None
    try:
        config = load(config_path)
    except OSError:
        return None
    values: set[Any] = set()
    for index in range(len(config.entries)):
        value = config.effective(index, "fit-max-tokens")
        if value is not None:
            values.add(value)
    if not values or not all(isinstance(value, bool) for value in values):
        return None
    return values.pop() if len(values) == 1 else None


def discover_configs(dirs: Sequence[Path], *, recursive: bool = False) -> list[Path]:
    """List the ``*.json`` config files in ``dirs``, sorted by file name.

    Missing or unreadable directories are skipped silently so callers can
    pass every configured candidate directory at once (G7: nothing is
    assumed about where configs live). ``recursive`` also descends into
    subdirectories.
    """
    found: list[Path] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        pattern = "**/*.json" if recursive else "*.json"
        try:
            found.extend(
                path
                for path in directory.glob(pattern)
                if not path.name.lower().endswith(".totals.json") and path.is_file()
            )
        except OSError:
            continue
    return sorted(found, key=lambda path: path.name)


def set_server_value(config: BasaltConfig, key: str, value: Any) -> None:
    """Set one ``server`` key in ``config.data``, creating the section when absent.

    A ``server`` value that is not an object is refused with ``TypeError``
    instead of being silently replaced — the user's document is never
    destroyed (G12).
    """
    server = config.data.get("server")
    if server is None:
        server = {}
        config.data["server"] = server
    if not isinstance(server, dict):
        raise TypeError('"server" is not an object; fix the raw JSON before editing server values')
    server[key] = value


def set_entry_value(config: BasaltConfig, index: int, key: str, value: Any) -> None:
    """Set ``key`` on model entry ``index``; ``IndexError`` for a bad index."""
    config.entries[index][key] = value


def add_model(config: BasaltConfig, model_path: Path | str, alias: str | None = None) -> int:
    """Append a model entry for ``model_path`` (stored relative to the config) and return its index.

    A missing or non-list ``models`` value is replaced by a fresh list: a
    broken model list is already an error state and has nothing worth
    keeping.
    """
    models = config.data.get("models")
    if not isinstance(models, list):
        models = []
        config.data["models"] = models
    entry: dict[str, Any] = {"model": relative_model_path(config.path, model_path)}
    if alias is not None:
        entry["alias"] = alias
    models.append(entry)
    return len(models) - 1


def remove_model(config: BasaltConfig, index: int) -> None:
    """Delete model entry ``index``; ``IndexError`` for a bad index."""
    del config.entries[index]


def set_model_file(config: BasaltConfig, index: int, model_path: Path | str) -> None:
    """Point entry ``index`` at ``model_path`` (stored relative to the config file)."""
    config.entries[index]["model"] = relative_model_path(config.path, model_path)


def relative_model_path(config_path: Path, model_path: Path | str) -> str:
    """Store ``model_path`` relative to the config file when it is inside the config's directory tree.

    Basalt reads ``model`` paths relative to the config file, so files under
    the config's directory are stored as POSIX-style relative paths;
    anything else — including a relative path that escapes via ``..`` —
    becomes an absolute path string so the entry keeps working from any
    working directory.
    """
    model = Path(model_path)
    base = config_path.resolve().parent
    candidate = model if model.is_absolute() else base / model
    return _relative_to_directory(base, candidate)


def _relative_to_directory(base: Path, candidate: Path) -> str:
    """``candidate`` as a POSIX-style path relative to directory ``base`` when it lies inside it, else absolute."""
    try:
        return candidate.resolve().relative_to(base).as_posix()
    except ValueError:
        return str(candidate) if candidate.is_absolute() else str(candidate.resolve())


def save_destination(
    path: Path, document: dict[str, Any], source: Path | None, expected_hash: str | None
) -> BasaltConfig:
    """Publish a new document exclusively or replace the exact revision the user confirmed."""
    if source and not _same_location(source.parent, path.parent):
        document = _rebased(document, source.parent, path.parent)
    config = BasaltConfig(path, document, expected_hash or "")
    if expected_hash is not None:
        save(config)
    else:
        content = _to_json(document).encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_bytes(content)
            if os.name == "nt":
                temporary.rename(path)
            else:
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        config.loaded_hash = hashlib.sha256(content).hexdigest()
    return config


def save(config: BasaltConfig, path: Path | None = None) -> Path:
    """Write ``config`` as Basalt-style JSON and return the file written.

    When the target is the loaded file itself, a sha256 mismatch against
    ``loaded_hash`` raises :class:`ConfigConflictError` and writes nothing —
    an external edit must never be lost (G12). Otherwise the previous
    content (when the file exists) is copied to a timestamped
    ``<stem>.json.bak-YYYYMMDD-HHMMSS`` next to the target (backups beyond
    ``BACKUP_KEEP`` are rotated away), the new content replaces the file
    atomically (temp file in the same directory + ``os.replace``), and
    ``loaded_hash`` is updated so an immediate re-save does not conflict.

    With another ``path`` ("save as") no conflict check applies — the user
    chose the target — and afterwards the document *is* that file:
    ``config.path`` becomes it and the next plain ``save`` writes there.
    Because Basalt resolves ``model``, ``tokenizer`` and ``image-dir``
    relative to the config file, a target in another directory gets those
    values re-based (on a copy, so a failed write leaves the document as it
    was) to keep pointing at the same files.
    """
    target = path if path is not None else config.path
    moving = not _same_location(target, config.path)
    if not moving:
        try:
            current = target.read_bytes()
        except FileNotFoundError:
            current = None
        if current is None or hashlib.sha256(current).hexdigest() != config.loaded_hash:
            raise ConfigConflictError(f"{target} changed on disk since it was loaded; reload or save to another file")
    data = config.data
    if moving and not _same_location(Path(target).parent, Path(config.path).parent):
        data = _rebased(data, Path(config.path).parent, Path(target).parent)
    text = _to_json(data)
    if target.exists():
        _backup(target)
    _atomic_write(target, text)
    config.data = data
    config.path = target
    config.loaded_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return target


def scan_weights(dirs: Sequence[Path], *, recursive: bool = True) -> list[WeightFile]:
    """Scan ``dirs`` for ``*.basalt`` model-weight files, sorted by path.

    Each result carries the file size and modification time for the weights
    table. Missing or unreadable directories (and files whose stat fails)
    are skipped. ``recursive`` is on by default because weight folders are
    usually nested.
    """
    found: list[WeightFile] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        pattern = "**/*.basalt" if recursive else "*.basalt"
        try:
            candidates = list(directory.glob(pattern))
        except OSError:
            continue
        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
                status = candidate.stat()
            except OSError:
                continue
            found.append(WeightFile(candidate, status.st_size, status.st_mtime))
    return sorted(found, key=lambda weight: str(weight.path))


def engine_keeps_stop(version: str | None) -> bool:
    """True when the engine version understands ``trim_stop`` (keeps the stop string).

    Basalt has kept the stop string that ended a generation since 1.122
    (``/api/extra/version`` reports e.g. ``"1.122.1-basalt-raw"``); older or
    unparsable versions get the legacy single-stop backfill instead.
    """
    if version is None:
        return False
    match = _VERSION_PREFIX.match(version)
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2))) >= _KEEP_STOP_MIN_VERSION


def _check_version(data: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    """Warn when the document is not unambiguously a v2 config."""
    if "version" not in data:
        issues.append(ConfigIssue("warning", "version", "Basalt requires a v2 config; this file has no version"))
        return
    version = data["version"]
    if isinstance(version, int) and not isinstance(version, bool) and version == CONFIG_VERSION:
        return
    shown = f"v{version}" if isinstance(version, int) and not isinstance(version, bool) else repr(version)
    issues.append(ConfigIssue("warning", "version", f"Basalt requires a v2 config; this file says {shown}"))


def _section_object(data: Mapping[str, Any], name: str, issues: list[ConfigIssue]) -> Mapping[str, Any] | None:
    """Return a section that is an object, or ``None`` after warning about a broken one."""
    if name not in data:
        return None
    value = data[name]
    if not isinstance(value, Mapping):
        issues.append(ConfigIssue("warning", name, f'"{name}" is not an object'))
        return None
    return value


def _check_server_keys(server: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    """Warn about unknown ``server`` keys and documented values out of range."""
    for key, value in server.items():
        if looks_like_api_key(key):
            issues.append(ConfigIssue("error", f"server.{key}", _API_KEY_MESSAGE))
            continue
        if key not in SERVER_KEYS and not _plausible_engine_flag(key):
            issues.append(ConfigIssue("warning", f"server.{key}", f'unknown key {key!r} in "server"'))
        elif key == "port" and not _is_int_in(value, 1, 65535):
            issues.append(ConfigIssue("warning", "server.port", '"port" must be an int 1..65535'))
        elif key in ("lazy", "open", "debug", "grammar") and not isinstance(value, bool):
            issues.append(ConfigIssue("warning", f"server.{key}", f'"{key}" must be a bool'))
        elif key == "more-samplers" and value not in ("on", "off"):
            issues.append(ConfigIssue("warning", "server.more-samplers", '"more-samplers" must be "on" or "off"'))


def _check_engine_keys(engine: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    """Warn about unknown ``engine`` keys and check the model options given there."""
    for key, value in engine.items():
        if looks_like_api_key(key):
            issues.append(ConfigIssue("error", f"engine.{key}", _API_KEY_MESSAGE))
            continue
        if key in MODEL_OPTION_KEYS:
            _check_model_option(key, value, "engine", issues)
        elif key == "max-context":
            _check_max_context(value, "engine", issues)
        elif not _plausible_engine_flag(key):
            issues.append(ConfigIssue("warning", f"engine.{key}", f'unknown key {key!r} in "engine"'))


def _check_models(data: Mapping[str, Any], config_path: Path | None, issues: list[ConfigIssue]) -> None:
    """Enforce the ``models`` safety rules and check each entry's keys and weights file."""
    models = data.get("models")
    if models is None:
        issues.append(ConfigIssue("error", "models", '"models" is missing'))
        return
    if not isinstance(models, list):
        issues.append(ConfigIssue("error", "models", '"models" must be a list'))
        return
    if not models:
        issues.append(ConfigIssue("error", "models", '"models" must not be empty'))
        return
    for index, entry in enumerate(models):
        prefix = f"models[{index}]"
        if not isinstance(entry, Mapping):
            issues.append(ConfigIssue("error", prefix, f"{prefix} is not an object"))
            continue
        for key, value in entry.items():
            if looks_like_api_key(key):
                issues.append(ConfigIssue("error", f"{prefix}.{key}", _API_KEY_MESSAGE))
            elif key in ENTRY_ONLY_KEYS:
                continue
            elif key in MODEL_OPTION_KEYS:
                _check_model_option(key, value, prefix, issues)
            elif key == "max-context":
                _check_max_context(value, prefix, issues)
            elif not _plausible_engine_flag(key):
                issues.append(ConfigIssue("warning", f"{prefix}.{key}", f"unknown key {key!r} in a model entry"))
        _check_model_value(entry.get("model"), prefix, config_path, issues)


def _check_model_value(value: Any, prefix: str, config_path: Path | None, issues: list[ConfigIssue]) -> None:
    """Error on a broken ``model`` value; warn when the weights file does not exist."""
    path = f"{prefix}.model"
    if not isinstance(value, str) or not value:
        issues.append(ConfigIssue("error", path, '"model" must be a non-empty path string'))
        return
    if config_path is None or value.startswith("~"):
        return
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = config_path.parent / candidate
    if not candidate.exists():
        issues.append(ConfigIssue("warning", path, f"model file not found: {value}"))


def _check_model_option(key: str, value: Any, prefix: str, issues: list[ConfigIssue]) -> None:
    """Warn when a documented model option value is outside its documented range."""
    if key == "max-running" and not _is_int_in(value, 1, RUNNING_MAX):
        issues.append(ConfigIssue("warning", f"{prefix}.max-running", f'"max-running" must be an int 1..{RUNNING_MAX}'))
    elif key == "vision" and not (_is_int(value) or isinstance(value, str) and value in _VISION_VALUES):
        issues.append(ConfigIssue("warning", f"{prefix}.vision", '"vision" must be "off", "dynamic", "cpu" or an int'))
    elif key in ("kv-pool", "grammar", "fit-max-tokens") and not isinstance(value, bool):
        issues.append(ConfigIssue("warning", f"{prefix}.{key}", f'"{key}" must be a bool'))


def _check_max_context(value: Any, prefix: str, issues: list[ConfigIssue]) -> None:
    """Warn when the ``max-context`` engine flag is not a positive int."""
    if not _is_int(value) or value <= 0:
        issues.append(ConfigIssue("warning", f"{prefix}.max-context", '"max-context" must be a positive int'))


def _plausible_engine_flag(key: str) -> bool:
    """True when ``key`` may be an engine flag this Basalt build knows (its ``--list-flags`` decides).

    Unknown-but-well-formed names are tolerated silently so a future Basalt
    keeps working; Basalt's command-line-only names are not config keys and
    a key containing ``_`` is never a Basalt flag name.
    """
    return key not in _CLI_ONLY_FLAGS and not key.startswith("--") and _PLAUSIBLE_FLAG.match(key) is not None


def _is_int(value: Any) -> bool:
    """True for a real ``int`` (``bool`` excluded: JSON booleans are not numbers)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_int_in(value: Any, low: int, high: int) -> bool:
    """True for a real ``int`` within ``low``..``high`` inclusive."""
    return _is_int(value) and low <= value <= high


def _same_location(a: Path, b: Path) -> bool:
    """True when two paths denote the same file or directory (made absolute; case-folded where the OS folds)."""
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _rebased(data: dict[str, Any], old_dir: Path, new_dir: Path) -> dict[str, Any]:
    """A copy of ``data`` whose config-relative paths resolve to the same files when read from ``new_dir``.

    Only relative values change: an absolute path (or one starting with ``~``) means the
    same thing wherever the config lives.
    """
    moved = copy.deepcopy(data)
    models = moved.get("models")
    if isinstance(models, list):
        for entry in models:
            if isinstance(entry, dict):
                _rebase_field(entry, "model", old_dir, new_dir)
    server = moved.get("server")
    if isinstance(server, dict):
        for key in ("tokenizer", "image-dir"):
            _rebase_field(server, key, old_dir, new_dir)
    return moved


def _rebase_field(holder: dict[str, Any], key: str, old_dir: Path, new_dir: Path) -> None:
    """Re-base ``holder[key]`` in place when it is a relative path or a list of them; other values are left alone."""
    value = holder.get(key)
    if isinstance(value, str):
        if _is_relative_path(value):
            holder[key] = _relative_to_directory(new_dir.resolve(), old_dir / value)
    elif isinstance(value, list):
        holder[key] = [
            _relative_to_directory(new_dir.resolve(), old_dir / item) if _is_relative_path(item) else item
            for item in value
        ]


def _is_relative_path(value: Any) -> bool:
    """True for a non-empty string path that is neither absolute nor ``~``-prefixed."""
    return isinstance(value, str) and bool(value) and not value.startswith("~") and not Path(value).is_absolute()


def _backup(target: Path) -> None:
    """Copy ``target`` to ``<stem>.json.bak-YYYYMMDD-HHMMSS`` and rotate older backups.

    Two saves within one second must not share a name: the second copy would
    replace the original with an intermediate version. A collision gets
    ``-1``, ``-2``… appended, which still sorts after the unsuffixed name.
    """
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = target.with_name(f"{target.stem}.json.bak-{stamp}")
    collision = 0
    while backup.exists():
        collision += 1
        backup = target.with_name(f"{target.stem}.json.bak-{stamp}-{collision}")
    shutil.copy2(target, backup)
    backups = sorted(target.parent.glob(f"{glob.escape(target.stem)}.json.bak-*"))
    for stale in backups[: max(len(backups) - BACKUP_KEEP, 0)]:
        stale.unlink()


def _atomic_write(target: Path, text: str) -> None:
    """Replace ``target`` with ``text`` via a temp file in the same directory plus ``os.replace``.

    The text is flushed to disk before the swap, and an existing file keeps
    its permission bits: ``mkstemp`` creates the temp file readable by its
    owner only, and copying nothing would quietly make a shared config
    private.
    """
    handle_fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if target.exists():
            shutil.copymode(target, temp)
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
