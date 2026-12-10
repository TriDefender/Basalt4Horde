"""Pydantic settings models for the worker.

Identity is deliberately absent: no field may change the bridge agent (G3) and no field
holds an API key (G2) — keys live in ``secrets.toml`` or environment variables (plan D10).
"""

from __future__ import annotations

import random
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from basalt_worker import constants

_MODEL_CONFIG = ConfigDict(extra="forbid", validate_assignment=True)
_FORBIDDEN_NAME_PARTS = ("colab", "tpu", "google")  # horde rejects these in worker names (plan 1.2.1 F9)


def _random_worker_name() -> str:
    """Return a horde-safe default name, ``BasaltWorker-`` plus four digits."""
    return f"BasaltWorker-{random.randrange(10_000):04d}"


class HordeSettings(BaseModel):
    """Connection to the AI Horde and the polling cadence of the monitors."""

    model_config = _MODEL_CONFIG

    url: str = constants.HORDE_DEFAULT_URL
    poll_interval_s: float = Field(default=1.0, ge=1.0)
    monitor_interval_s: float = Field(default=20.0, ge=5.0)
    models_refresh_interval_s: float = Field(default=300.0, ge=30.0)

    @field_validator("url")
    @classmethod
    def _normalise_url(cls, value: str) -> str:
        """Require an http(s) URL and strip the trailing slash so joins never double up."""
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("url must be an http(s) URL with a host")
        return value.rstrip("/")


class WorkerSettings(BaseModel):
    """Worker identity, generation policy and the stop/maintenance behaviour (plan D7)."""

    model_config = _MODEL_CONFIG

    name: str = Field(default_factory=_random_worker_name)
    sampler_policy: Literal["closest", "strict"] = "closest"
    prompt_thinking: Literal["off", "on", "pass"] = "off"
    auto_think_off: bool = True
    stop_drain_timeout_s: float = Field(default=120.0, ge=0)
    exit_drain_timeout_s: float = Field(default=30.0, ge=0)
    maintenance_on_stop: bool = True
    maintenance_message: str = Field(default="Stopped by its operator (BasaltWorker)", max_length=1000)
    fault_guard_auto_pause: bool = False

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        """Enforce the horde's worker-name rules: 5..100 chars, no colab/tpu/google (F9)."""
        if not 5 <= len(value) <= 100:
            raise ValueError("worker name must be 5 to 100 characters long")
        lowered = value.lower()
        for part in _FORBIDDEN_NAME_PARTS:
            if part in lowered:
                raise ValueError(f"worker name must not contain {part!r}")
        return value


class CardOverrideSettings(BaseModel):
    """User overrides for the model card; every ``None`` field means "take the automatic value"."""

    model_config = _MODEL_CONFIG

    model_name: str | None = None
    max_length: int | None = Field(default=None, ge=1, le=16384)
    max_context_length: int | None = Field(default=None, ge=80, le=1_048_576)
    threads: int | None = Field(default=None, ge=1, le=50)
    prompt_jobs: bool = True
    chat_jobs: bool = True
    chat_features: list[str] | None = None
    image_transports: list[str] | None = None
    tools_max_temperature: float | None = Field(default=None, ge=0)
    priority_usernames: list[str] = Field(default_factory=list)
    vision: Literal["auto", "on", "off"] = "auto"
    prompt_overflow_refused: Literal["auto", "on", "off"] = "auto"


class EngineSettings(BaseModel):
    """Basalt engine connection and managed-mode launch options (plan G7)."""

    model_config = _MODEL_CONFIG

    mode: Literal["managed", "attached"] = "attached"
    url: str = "http://127.0.0.1:8080"
    binary: str | None = None
    python: str | None = None
    config_dirs: list[str] = Field(default_factory=list)
    model_dirs: list[str] = Field(default_factory=list)
    active_config: str | None = None
    more_samplers: bool = True  # launch ignores this: a managed start always passes --more-samplers on
    auto_restart: bool = True
    start_timeout_s: float = Field(default=900.0, ge=10)

    @field_validator("config_dirs", "model_dirs")
    @classmethod
    def normalize_directories(cls, directories: list[str]) -> list[str]:
        """Accept Explorer's Copy as path format, including previously saved entries."""
        cleaned = []
        for directory in directories:
            path = directory.strip()
            if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
                path = path[1:-1]
            if not path or '"' in path:
                raise ValueError("Enter a directory path without embedded or unmatched double quotes.")
            cleaned.append(path)
        return cleaned


class AdapterSettings(BaseModel):
    """Instruct-format adaptation: target format table and extra adapter directories."""

    model_config = _MODEL_CONFIG

    target: str = "ChatML"
    extra_dirs: list[str] = Field(default_factory=list)


class UiSettings(BaseModel):
    """Interface preferences; prompt visibility defaults to off for privacy (plan G11)."""

    model_config = _MODEL_CONFIG

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    show_prompts: bool = False


class Settings(BaseModel):
    """The whole non-secret configuration, grouped into six sections."""

    model_config = _MODEL_CONFIG

    horde: HordeSettings = Field(default_factory=HordeSettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)
    engine: EngineSettings = Field(default_factory=EngineSettings)
    card: CardOverrideSettings = Field(default_factory=CardOverrideSettings)
    adapters: AdapterSettings = Field(default_factory=AdapterSettings)
    ui: UiSettings = Field(default_factory=UiSettings)
