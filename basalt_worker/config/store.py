"""TOML persistence for settings and secrets.

Settings and secrets are separate files; writes are atomic and secrets are
chmod 0600 on POSIX and masked in any string form, so a key can never leak through repr.
"""

from __future__ import annotations

import os
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import tomli_w
from pydantic import ValidationError

from basalt_worker.config import paths
from basalt_worker.config.settings import (
    AdapterSettings,
    CardOverrideSettings,
    EngineSettings,
    HordeSettings,
    Settings,
    UiSettings,
    WorkerSettings,
)

_SECTION_MODELS: dict[str, type] = {
    "horde": HordeSettings,
    "worker": WorkerSettings,
    "engine": EngineSettings,
    "card": CardOverrideSettings,
    "adapters": AdapterSettings,
    "ui": UiSettings,
}
_SECRET_KEYS = ("horde_api_key", "basalt_api_key")
_BRIDGE_AGENT_HINT = " (the bridge agent is fixed; API keys go to secrets.toml or HORDE_API_KEY)"
_KEY_HINT = " (API keys go to secrets.toml or the HORDE_API_KEY / BASALT_API_KEY environment variables)"


class SettingsError(Exception):
    """A settings or secrets file cannot be read, parsed or validated; the message names the key path and the file."""


@dataclass(frozen=True)
class Secrets:
    """The two API keys the worker needs; never log or repr them unmasked."""

    horde_api_key: str | None = None
    basalt_api_key: str | None = None

    def masked(self, name: str) -> str:
        """Return ``name``'s value with only its last four characters visible."""
        values = {"horde_api_key": self.horde_api_key, "basalt_api_key": self.basalt_api_key}
        return _mask(values[name])

    def __repr__(self) -> str:
        """Show masked values only, so an accidental repr in a log cannot leak a key."""
        return (
            f"Secrets(horde_api_key={self.masked('horde_api_key')!r}, basalt_api_key={self.masked('basalt_api_key')!r})"
        )

    def __str__(self) -> str:
        """Match :meth:`__repr__` so str() is as safe as repr()."""
        return self.__repr__()


def _mask(value: str | None) -> str:
    """Mask one secret value, keeping only a four-character tail for recognition."""
    if not value:
        return "(unset)"
    if len(value) <= 4:
        return "****"
    return f"****{value[-4:]}"


def load_settings(directory: Path | None = None) -> Settings:
    """Load ``settings.toml`` from ``directory`` (default: the platform config dir).

    A missing file is created with the defaults and written back, so the randomly drawn
    worker name sticks for later runs. Unreadable TOML, unknown keys and invalid values
    raise :class:`SettingsError` naming the offending key path and the file.
    """
    directory = paths.config_dir() if directory is None else directory
    path = paths.settings_path(directory)
    if not path.exists():
        fresh = Settings()
        save_settings(fresh, directory)
        return fresh
    data = _read_toml(path)
    _reject_unknown_setting_keys(data, path)
    try:
        return Settings.model_validate(data)
    except ValidationError as exc:
        raise _validation_error(exc, path) from exc


def save_settings(settings: Settings, directory: Path | None = None) -> Path:
    """Write ``settings`` to ``settings.toml`` atomically (temp file, fsync, replace).

    ``None`` values are omitted so stored files stay small and "auto" stays implicit.
    Returns the written path.
    """
    directory = paths.config_dir() if directory is None else directory
    path = paths.settings_path(directory)
    return _atomic_write(path, tomli_w.dumps(_strip_none(settings.model_dump())))


def load_secrets(directory: Path | None = None) -> Secrets:
    """Load ``secrets.toml`` from ``directory``; a missing file yields empty :class:`Secrets`."""
    directory = paths.config_dir() if directory is None else directory
    path = paths.secrets_path(directory)
    if not path.exists():
        return Secrets()
    data = _read_toml(path)
    for key, value in data.items():
        if key not in _SECRET_KEYS:
            raise SettingsError(
                f"unknown key '{key}' in {path}: secrets.toml accepts only {', '.join(repr(k) for k in _SECRET_KEYS)}"
            )
        if not isinstance(value, str):
            raise SettingsError(f"invalid value for '{key}' in {path}: expected a string")
    return Secrets(horde_api_key=data.get("horde_api_key"), basalt_api_key=data.get("basalt_api_key"))


def save_secrets(secrets: Secrets, directory: Path | None = None) -> Path:
    """Write ``secrets`` to ``secrets.toml`` atomically; POSIX gets owner-only mode 0600."""
    directory = paths.config_dir() if directory is None else directory
    path = paths.secrets_path(directory)
    data = {
        key: value
        for key, value in (("horde_api_key", secrets.horde_api_key), ("basalt_api_key", secrets.basalt_api_key))
        if value is not None
    }
    return _atomic_write(path, tomli_w.dumps(data), private=True)


def resolve_horde_key(secrets: Secrets, environ: Mapping[str, str] | None = None) -> str | None:
    """Return the Horde API key: ``HORDE_API_KEY`` from the environment wins, else the file."""
    return _resolve_key(secrets.horde_api_key, "HORDE_API_KEY", environ)


def resolve_basalt_key(secrets: Secrets, environ: Mapping[str, str] | None = None) -> str | None:
    """Return the Basalt API key: ``BASALT_API_KEY`` from the environment wins, else the file."""
    return _resolve_key(secrets.basalt_api_key, "BASALT_API_KEY", environ)


def _resolve_key(file_value: str | None, env_name: str, environ: Mapping[str, str] | None) -> str | None:
    """Pick the environment value when set and non-empty, otherwise the file value."""
    environment = os.environ if environ is None else environ
    from_env = environment.get(env_name)
    return from_env if from_env else file_value


def _read_toml(path: Path) -> dict:
    """Read and parse a TOML file, mapping every failure to :class:`SettingsError` naming the file."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SettingsError(f"cannot read {path}: {exc}") from exc
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"cannot parse {path}: {exc}") from exc
    return data


def _reject_unknown_setting_keys(data: dict, path: Path) -> None:
    """Fail on any key that is not a field of :class:`Settings` or of its section models."""
    for section, value in data.items():
        model = _SECTION_MODELS.get(section)
        if model is None:
            raise _unknown_key_error(section, section, path)
        if isinstance(value, dict):
            for key in value:
                if key not in model.model_fields:
                    raise _unknown_key_error(f"{section}.{key}", key, path)


def _unknown_key_error(key_path: str, key: str, path: Path) -> SettingsError:
    """Build the rejection message; identity and key fields get an explanatory hint."""
    lowered = key.lower()
    hint = ""
    if "bridge_agent" in lowered:
        hint = _BRIDGE_AGENT_HINT
    elif "api_key" in lowered or "apikey" in lowered:
        hint = _KEY_HINT
    return SettingsError(f"unknown key '{key_path}' in {path}: not a setting of this application{hint}")


def _validation_error(exc: ValidationError, path: Path) -> SettingsError:
    """Convert a pydantic failure into :class:`SettingsError` naming the dotted key path."""
    first = exc.errors()[0]
    location = ".".join(str(part) for part in first["loc"])
    return SettingsError(f"invalid value for '{location}' in {path}: {first['msg']}")


def _strip_none(value: object) -> object:
    """Recursively drop ``None`` values, which tomli-w cannot serialise."""
    if isinstance(value, dict):
        return {key: _strip_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_strip_none(item) for item in value]
    return value


def _atomic_write(path: Path, content: str, *, private: bool = False) -> Path:
    """Write ``content`` to ``path`` via a temp file in the same directory, fsync, then replace.

    ``os.replace`` is atomic, so a crash mid-write can never truncate the file. ``private``
    restricts the file to the owner on POSIX.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        if private and os.name == "posix":
            os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return path
