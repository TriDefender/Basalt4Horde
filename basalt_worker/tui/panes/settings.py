"""Editable runtime settings and first-run Horde credential setup."""

from __future__ import annotations

import asyncio

from pydantic import ValidationError
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.markup import escape
from textual.widgets import Button, Input, Static
from textual.worker import Worker, WorkerCancelled, get_current_worker

from basalt_worker.config.settings import Settings
from basalt_worker.config.store import Secrets, SettingsError, load_secrets, save_secrets
from basalt_worker.constants import BRIDGE_AGENT, __version__
from basalt_worker.engine.ports import WorkerRefused
from basalt_worker.tui.messages import FirstRunDone, SettingsSave
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState

__all__ = ["SettingsPane"]


class SettingsPane(Pane):
    """Edit connection, worker, and runtime settings without exposing stored keys."""

    NAME = "settings"
    TITLE = "Settings"
    DEFAULT_CSS = """
    #settings-fields { height: 1fr; }
    #settings-actions { height: auto; }
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._settings = Settings()
        self._initialized = False
        self._unconfigured = False
        self._validated = False
        self._validated_url: str | None = None
        self._key_committing = False
        self._key_worker: Worker[None] | None = None

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE, classes="section-title", id="pane-title")
        yield Static("", id="first-run", classes="muted")
        yield Static("Horde API key (masked; checked before saving)", classes="muted")
        yield Input(password=True, id="horde-key", placeholder="Enter Horde API key")
        with Horizontal(id="key-actions"):
            yield Button("Validate & save", id="validate-key", variant="primary")
            yield Button("Cancel key entry", id="cancel-key")
        yield Static("", id="key-result", classes="muted")
        yield Static("Basalt API key (optional; blank keeps saved key)", classes="muted")
        yield Input(password=True, id="basalt-key", placeholder="Enter Basalt key")
        yield Button("Save Basalt key", id="save-basalt-key")
        with VerticalScroll(id="settings-fields"):
            for title, widget_id, password in (
                ("Horde URL", "horde-url", False),
                ("Worker name", "worker-name", False),
                ("Horde poll interval (seconds)", "poll-interval", False),
                ("Monitor interval (seconds)", "monitor-interval", False),
                ("Models refresh interval (seconds)", "models-interval", False),
                ("Engine mode (managed or attached)", "engine-mode", False),
                ("Basalt URL", "engine-url", False),
                ("Basalt binary (blank = discover)", "engine-binary", False),
                ("Python executable (blank = discover)", "engine-python", False),
                ("Config directories (comma-separated)", "config-dirs", False),
                ("Model directories (comma-separated)", "model-dirs", False),
                ("Active config (blank = none)", "active-config", False),
                ("Sampler policy (closest or strict)", "sampler-policy", False),
                ("Prompt thinking (off, on, or pass)", "prompt-thinking", False),
                ("Adapter target", "adapter-target", False),
                ("Extra adapter directories", "adapter-dirs", False),
                ("Log level", "log-level", False),
            ):
                yield Static(title, classes="muted")
                yield Input(id=widget_id, password=password)
        with Horizontal(id="settings-actions"):
            yield Button("Save settings", id="save-settings", variant="primary")
            yield Button("Cancel edits", id="cancel-edits")
        yield Static("", id="settings-result", classes="muted")
        yield Static(f"BasaltWorker v{__version__} · bridge agent {BRIDGE_AGENT} (fixed)", id="about", classes="muted")

    def render_state(self, state: UiState) -> None:
        settings = state.settings or self._settings
        changed = settings != self._settings
        self._settings = settings
        self._unconfigured = state.worker_state == "unconfigured"
        self.query_one("#first-run", Static).update(
            "First run: validate a Horde key, then save settings." if self._unconfigured else "Configuration is active."
        )
        if changed or not self._initialized:
            self._fill(settings)
            self._initialized = True

    def _fill(self, s: Settings) -> None:
        fields = {
            "horde-url": s.horde.url,
            "worker-name": s.worker.name,
            "poll-interval": str(s.horde.poll_interval_s),
            "monitor-interval": str(s.horde.monitor_interval_s),
            "models-interval": str(s.horde.models_refresh_interval_s),
            "engine-mode": s.engine.mode,
            "engine-url": s.engine.url,
            "engine-binary": s.engine.binary or "",
            "engine-python": s.engine.python or "",
            "config-dirs": ", ".join(s.engine.config_dirs),
            "model-dirs": ", ".join(s.engine.model_dirs),
            "active-config": s.engine.active_config or "",
            "sampler-policy": s.worker.sampler_policy,
            "prompt-thinking": s.worker.prompt_thinking,
            "adapter-target": s.adapters.target,
            "adapter-dirs": ", ".join(s.adapters.extra_dirs),
            "log-level": s.ui.log_level,
        }
        for name, value in fields.items():
            self.query_one(f"#{name}", Input).value = value

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "validate-key":
                if self._key_worker is None:
                    key = self.query_one("#horde-key", Input).value.strip()
                    url = self.query_one("#horde-url", Input).value.strip()
                    self._key_worker = self.run_worker(
                        self._validate_key(key, url), group="key", exclusive=True, exit_on_error=False
                    )
            case "cancel-key":
                if self._key_committing:
                    self.query_one("#key-result", Static).update("Credential installation is committing; please wait.")
                    return
                if self._key_worker is not None:
                    self._key_worker.cancel()
                self.query_one("#horde-key", Input).value = ""
                self.query_one("#key-result", Static).update("Cancelled; key was not saved.")
            case "save-basalt-key":
                field = self.query_one("#basalt-key", Input)
                if field.value.strip():
                    try:
                        old = load_secrets()
                        save_secrets(Secrets(old.horde_api_key, field.value.strip()))
                    except (OSError, SettingsError) as exc:
                        self.query_one("#settings-result", Static).update(f"Credential not saved: {escape(str(exc))}")
                    else:
                        field.value = ""
                        self.query_one("#settings-result", Static).update("Basalt credential saved separately.")
            case "save-settings":
                self._save()
            case "cancel-edits":
                self._fill(self._settings)
                self.query_one("#settings-result", Static).update("Edits cancelled.")

    async def _validate_key(self, key: str, url: str) -> None:
        result = self.query_one("#key-result", Static)
        if not key:
            result.update("Enter a key first.")
            self._key_worker = None
            return
        result.update("Validating account…")
        try:
            worker = get_current_worker()

            def set_commit_state(committing: bool) -> None:
                self._key_committing = committing
                self.query_one("#cancel-key", Button).disabled = committing
                if committing:
                    result.update("Saving credential and enabling the worker…")

            account = await self.app.save_horde_key(
                key,
                url=url,
                cancelled=lambda: worker.is_cancelled or self.query_one("#horde-url", Input).value.strip() != url,
                commit_state=set_commit_state,
            )
        except asyncio.CancelledError:
            result.update("Cancelled; key was not saved.")
        except WorkerCancelled:
            result.update("Cancelled; key was not saved.")
        except (ValueError, ValidationError, SettingsError, OSError, WorkerRefused) as exc:
            result.update(f"Key not saved: {escape(str(exc))}")
        else:
            self._validated = True
            self._validated_url = url
            self.query_one("#horde-key", Input).value = ""
            result.update(f"Validated for {escape(str(account.get('username', 'account')))}; key saved.")
        finally:
            self._key_worker = None

    def _save(self) -> None:
        if self._unconfigured and (
            not self._validated or self._validated_url != self.query_one("#horde-url", Input).value.strip()
        ):
            self.query_one("#settings-result", Static).update("Validate the Horde key before completing first run.")
            return

        def read(name: str) -> str:
            return self.query_one(f"#{name}", Input).value.strip()

        try:
            d = self._settings.model_dump()
            d["horde"].update(
                url=read("horde-url"),
                poll_interval_s=float(read("poll-interval")),
                monitor_interval_s=float(read("monitor-interval")),
                models_refresh_interval_s=float(read("models-interval")),
            )
            d["worker"].update(
                name=read("worker-name"), sampler_policy=read("sampler-policy"), prompt_thinking=read("prompt-thinking")
            )
            d["engine"].update(
                mode=read("engine-mode"),
                url=read("engine-url"),
                binary=read("engine-binary") or None,
                python=read("engine-python") or None,
                config_dirs=_split(read("config-dirs")),
                model_dirs=_split(read("model-dirs")),
                active_config=read("active-config") or None,
            )
            d["adapters"].update(target=read("adapter-target"), extra_dirs=_split(read("adapter-dirs")))
            d["ui"]["log_level"] = read("log-level").upper()
            settings = Settings.model_validate(d)
        except (ValueError, ValidationError) as exc:
            self.query_one("#settings-result", Static).update(f"Not saved: {escape(str(exc))}")
            return
        self.post_message(FirstRunDone(settings) if self._unconfigured else SettingsSave(settings))
        self.query_one("#settings-result", Static).update("Saving settings…")


def _split(text: str) -> list[str]:
    return [value.strip() for value in text.split(",") if value.strip()]
