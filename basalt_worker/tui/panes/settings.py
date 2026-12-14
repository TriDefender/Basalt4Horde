"""Editable runtime settings and first-run Horde credential setup."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from pydantic import ValidationError
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, Collapsible, Input, Static
from textual.worker import Worker, get_current_worker

from basalt_worker.config.settings import Settings
from basalt_worker.config.store import Secrets, SettingsError, load_secrets, save_secrets
from basalt_worker.console import terminal_safe
from basalt_worker.engine.ports import WorkerRefused
from basalt_worker.tui.messages import FirstRunDone, SettingsSave
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState

__all__ = ["SettingsPane"]

_CHOICES = {
    "mode": ("attached", "managed"),
    "sampler-policy": ("closest", "strict"),
    "prompt-thinking": ("off", "on", "pass"),
    "log-level": ("DEBUG", "INFO", "WARNING", "ERROR"),
}


@dataclass
class SettingsDraft:
    base: Settings
    fields: dict[str, str]
    choices: dict[str, str]


_drafts: WeakKeyDictionary[App, SettingsDraft] = WeakKeyDictionary()


class SettingsPane(Pane):
    """Edit connection, worker, and runtime settings without exposing stored keys."""

    NAME = "settings"
    TITLE = "Settings"
    DEFAULT_CSS = """
    #settings-fields { height: 1fr; }
    #key-actions, #settings-actions { height: auto; }
    .settings-choice { height: 3; }
    .settings-choice Button { width: 1fr; min-width: 0; }
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._settings = Settings()
        self._choices: dict[str, str] = {}
        self._submitted_settings: Settings | None = None
        self._initialized = False
        self._unconfigured = False
        self._key_committing = False
        self._key_worker: Worker[None] | None = None
        self._ordinary_inputs: dict[str, Input] = {}

    def compose(self) -> ComposeResult:
        # Result lines carry exception text and the horde's account name: markup off so
        # they show as they are, terminal_safe so a terminal obeys nothing in them.
        yield Static(self.TITLE, classes="section-title", id="pane-title", markup=False)
        yield Static("", id="first-run", classes="muted", markup=False)
        with VerticalScroll(id="settings-fields"):
            with Collapsible(title="API keys", id="credentials", collapsed=False):
                yield Static("Horde API key", classes="muted", markup=False)
                yield Input(password=True, id="horde-key", placeholder="Enter Horde API key")
                with Horizontal(id="key-actions"):
                    yield Button("Connect to Horde", id="validate-key", variant="primary")
                    yield Button("Cancel key entry", id="cancel-key")
                yield Static("", id="key-result", classes="muted", markup=False)
                yield Static("Basalt API key · optional", classes="muted", markup=False)
                yield Input(password=True, id="basalt-key", placeholder="Enter Basalt key")
                yield Button("Save Basalt key", id="save-basalt-key")
            for title, widget_id, password in (
                ("Horde URL", "horde-url", False),
                ("Worker name on Horde", "worker-name", False),
                ("Horde poll interval (seconds)", "poll-interval", False),
                ("Monitor interval (seconds)", "monitor-interval", False),
                ("Models refresh interval (seconds)", "models-interval", False),
                ("Engine mode", "engine-mode", False),
                ("Basalt URL", "engine-url", False),
                ("Basalt binary (blank = discover)", "engine-binary", False),
                ("Python executable (blank = discover)", "engine-python", False),
                ("Config directories (comma-separated)", "config-dirs", False),
                ("Active config (blank = none)", "active-config", False),
                ("Sampler policy", "sampler-policy", False),
                ("Prompt thinking", "prompt-thinking", False),
                ("Log level", "log-level", False),
            ):
                yield Static(title, classes="muted", markup=False)
                group = "mode" if widget_id == "engine-mode" else widget_id
                if group in _CHOICES:
                    with Horizontal(id=widget_id, classes="settings-choice"):
                        for option in _CHOICES[group]:
                            yield Button(option.title(), id=f"{group}-{option.lower()}", classes="choice-button")
                else:
                    yield Input(id=widget_id, password=password)
        with Horizontal(id="settings-actions"):
            yield Button("Save settings", id="save-settings", variant="primary")
            yield Button("Cancel edits", id="cancel-edits")
        yield Static("", id="settings-result", classes="muted", markup=False)

    def render_state(self, state: UiState) -> None:
        if self._submitted_settings is not None and state.settings is self._submitted_settings:
            engine_changed = self._settings.engine != self._submitted_settings.engine
            self.query_one("#settings-result", Static).update(
                "Settings saved. Quit and reopen BasaltWorker to use the new engine settings."
                if engine_changed
                else "Settings saved."
            )
            self._submitted_settings = None
        settings = state.settings or self._settings
        changed = settings != self._settings
        self._settings = settings
        self._unconfigured = state.worker_state == "unconfigured"
        self.query_one("#first-run", Static).update(
            "First run: save any settings first. Connecting enables jobs as soon as the engine is ready."
            if self._unconfigured
            else ""
        )
        if changed or not self._initialized:
            self._fill(settings)
            if not self._initialized:
                self.query_one("#credentials", Collapsible).collapsed = not self._unconfigured
                draft = _drafts.pop(self.app, None)
                if draft is not None and draft.base == settings:
                    for name, value in draft.fields.items():
                        self._ordinary_inputs[name].value = value
                    for group, choice in draft.choices.items():
                        self._select(group, choice)
            self._initialized = True

    def on_unmount(self) -> None:
        if self._initialized:
            _drafts[self.app] = SettingsDraft(
                self._settings,
                {name: widget.value for name, widget in self._ordinary_inputs.items()},
                self._choices.copy(),
            )

    def _fill(self, s: Settings) -> None:
        fields = {
            "horde-url": s.horde.url,
            "worker-name": s.worker.name,
            "poll-interval": str(s.horde.poll_interval_s),
            "monitor-interval": str(s.horde.monitor_interval_s),
            "models-interval": str(s.horde.models_refresh_interval_s),
            "engine-url": s.engine.url,
            "engine-binary": s.engine.binary or "",
            "engine-python": s.engine.python or "",
            "config-dirs": ", ".join(s.engine.config_dirs),
            "active-config": s.engine.active_config or "",
        }
        for name, value in fields.items():
            widget = self.query_one(f"#{name}", Input)
            self._ordinary_inputs[name] = widget
            widget.value = value
        self._select("mode", s.engine.mode)
        self._select("sampler-policy", s.worker.sampler_policy)
        self._select("prompt-thinking", s.worker.prompt_thinking)
        self._select("log-level", s.ui.log_level)

    def _select(self, group: str, value: str) -> None:
        self._choices[group] = value
        for option in _CHOICES[group]:
            button = self.query_one(f"#{group}-{option.lower()}", Button)
            button.variant = "primary" if option == value else "default"
            button.label = ("● " if option == value else "○ ") + option.title()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.has_class("choice-button") and event.button.id:
            group, value = event.button.id.rsplit("-", 1)
            self._select(group, value.upper() if group == "log-level" else value)
            return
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
                        self.query_one("#settings-result", Static).update(
                            f"Credential not saved: {terminal_safe(str(exc))}"
                        )
                    else:
                        field.value = ""
                        self.query_one("#settings-result", Static).update(
                            "Basalt key saved. Quit and reopen BasaltWorker to use it."
                        )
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
        except (ValueError, ValidationError, SettingsError, OSError, WorkerRefused) as exc:
            result.update(f"Key not saved: {terminal_safe(str(exc))}")
        else:
            self.query_one("#horde-key", Input).value = ""
            result.update(f"Validated for {terminal_safe(str(account.get('username', 'account')))}; key saved.")
        finally:
            self._key_worker = None

    def _save(self) -> None:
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
                name=read("worker-name"),
                sampler_policy=self._choices["sampler-policy"],
                prompt_thinking=self._choices["prompt-thinking"],
            )
            d["engine"].update(
                mode=self._choices["mode"],
                url=read("engine-url"),
                binary=read("engine-binary") or None,
                python=read("engine-python") or None,
                config_dirs=_split(read("config-dirs")),
                active_config=read("active-config") or None,
            )
            d["ui"]["log_level"] = self._choices["log-level"]
            settings = Settings.model_validate(d)
        except (ValueError, ValidationError) as exc:
            self.query_one("#settings-result", Static).update(f"Not saved: {terminal_safe(str(exc))}")
            return
        self._submitted_settings = settings
        self.query_one("#settings-result", Static).update("")
        self.post_message(FirstRunDone(settings) if self._unconfigured else SettingsSave(settings))


def _split(text: str) -> list[str]:
    return [value.strip() for value in text.split(",") if value.strip()]
