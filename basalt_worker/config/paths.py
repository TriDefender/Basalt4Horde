"""Platform directories for configuration and logs.

All application files live under one config directory (plan D10/D16) so tests and
portable installs can redirect everything with a single environment variable.
"""

from __future__ import annotations

import os
from pathlib import Path

import platformdirs

from basalt_worker import constants

CONFIG_DIR_ENV = "BASALT_WORKER_CONFIG_DIR"
LOG_DIR_ENV = "BASALT_WORKER_LOG_DIR"


def _dir_from_env(env_name: str) -> Path | None:
    """Return the absolute directory named by ``env_name``, or None when unset.

    A relative path would scatter files depending on the working directory, so it is rejected.
    """
    raw = os.environ.get(env_name)
    if raw is None:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ValueError(f"{env_name} must be set to an absolute path, got {raw!r}")
    return candidate


def _ensure(directory: Path) -> Path:
    """Create ``directory`` (with parents) when missing and return it."""
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def config_dir() -> Path:
    """Return the configuration directory, creating it when missing.

    ``BASALT_WORKER_CONFIG_DIR`` wins when set (absolute path required); otherwise the
    platform user config dir for :data:`constants.APP_NAME` is used.
    """
    directory = _dir_from_env(CONFIG_DIR_ENV)
    if directory is None:
        directory = Path(platformdirs.user_config_dir(constants.APP_NAME, appauthor=False))
    return _ensure(directory)


def log_dir() -> Path:
    """Return the log directory, creating it when missing.

    ``BASALT_WORKER_LOG_DIR`` wins when set (absolute path required); otherwise the
    platform user log dir for :data:`constants.APP_NAME` is used.
    """
    directory = _dir_from_env(LOG_DIR_ENV)
    if directory is None:
        directory = Path(platformdirs.user_log_dir(constants.APP_NAME, appauthor=False))
    return _ensure(directory)


def settings_path(directory: Path) -> Path:
    """Return the non-secret settings file inside ``directory``."""
    return directory / "settings.toml"


def secrets_path(directory: Path) -> Path:
    """Return the secrets file inside ``directory`` (kept separate from settings, plan D10)."""
    return directory / "secrets.toml"


def user_adapters_dir(directory: Path) -> Path:
    """Return the user's instruct-adapter directory inside ``directory`` (not created here)."""
    return directory / "adapters"


def lock_path(directory: Path) -> Path:
    """Return the single-instance PID lock file inside ``directory`` (plan D16)."""
    return directory / "basalt-worker.lock"
