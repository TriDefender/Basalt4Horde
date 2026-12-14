"""Single-model Basalt config selection and editing."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.markup import escape
from textual.timer import Timer
from textual.widgets import Input, Static, TextArea

from basalt_worker.adapters import basalt_config
from basalt_worker.i18n import tr
from basalt_worker.tui.messages import EngineAction, EngineConfigSave, EngineConfigSelect, SettingsSave
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone

__all__ = ["EngineConfigPane"]

_BOOLEAN_CHOICES = {"default": None, "on": True, "off": False}
#: Grammar takes explicit choices only: a config without the key shows no selection and stays absent.
_ON_OFF_CHOICES = {"on": True, "off": False}
_CHOICES = {
    "kv-pool": _BOOLEAN_CHOICES,
    "grammar": _ON_OFF_CHOICES,
    "more-samplers": {"on": "on", "off": "off"},
    "vision": {"default": None, "off": "off", "dynamic": "dynamic", "cpu": "cpu", "gpu": 0},
}


class EngineConfigPane(Pane):
    """Select a config for the next launch and edit its model settings."""

    NAME = "engine_config"
    TITLE = "Engine config"
    DEFAULT_CSS = """
    #config-editor { height: 1fr; min-height: 6; }
    #pane-body { height: 1fr; }
    #config-scroll { width: 1fr; height: 1fr; min-height: 0; }
    #config-list { height: auto; max-height: 8; }
    .config-action { width: 1fr; }
    #config-status { height: auto; }
    .config-field { height: 3; }
    #config-form { height: auto; }
    #config-form-title { height: 1; }
    #max_running { border: round $border; }
    #config-editor { min-height: 8; }
    #save-as-path { height: 3; }
    #attached-restart-hint { height: auto; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._rendered_path: str | None = None
        self._rendered_config_id: int | None = None
        self._listed_paths: dict[Path, ClickableRow] = {}
        self._directories: tuple[str, ...] | None = None
        self._selected_path: Path | None = None
        self._config_row_number = 0
        self._can_restart = False
        self._restart_save_pending: dict[str, Any] | None = None
        self._restart_save_timer: Timer | None = None
        self._restart_save_ticks = 0
        self._loading_form = False
        self._choices: dict[str, Any] = {}
        self._new_draft = False

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title")
        with Horizontal(id="pane-body"), VerticalScroll(id="config-scroll", classes="scroll"):
            yield HotZone(tr("engine_config.action.apply_restart"), id="config-apply-restart", classes="config-action")
            yield Static("", id="attached-restart-hint", classes="muted")
            yield Static(tr("engine_config.config_files"), classes="muted")
            yield Static(tr("engine_config.no_configs"), id="config-empty", classes="muted")
            yield VerticalScroll(id="config-list", classes="scroll")
            with Horizontal(classes="row"):
                yield HotZone(tr("engine_config.action.scan"), id="scan-configs", classes="config-action")
                yield HotZone(tr("engine_config.action.reload"), id="reload-config", classes="config-action")
            with Horizontal(classes="row"):
                yield HotZone(tr("engine_config.action.save"), id="save-config", classes="config-action")
                yield HotZone(tr("engine_config.action.save_as"), id="save-as-config", classes="config-action")
                yield HotZone(tr("engine_config.action.advanced_json"), id="toggle-json", classes="config-action")
            yield Static(tr("engine_config.save_as_destination"), classes="muted")
            yield Input(placeholder=tr("engine_config.placeholder.save_as_path"), id="save-as-path")
            yield Static(tr("engine_config.status_initial"), id="config-status", classes="muted")
            yield Static(tr("engine_config.model_settings"), id="config-form-title", classes="section-title")
            with Vertical(id="config-form"):
                for field, key in _FORM_FIELDS:
                    label = tr(key)
                    if field not in _CHOICES:
                        yield Input(placeholder=label, id=_field_id(field), classes="config-field")
                        continue
                    yield Static(label, classes="muted")
                    options = list(_CHOICES[field])
                    for start in range(0, len(options), 3):
                        with Horizontal(classes="row"):
                            for option in options[start : start + 3]:
                                yield HotZone(
                                    tr(f"engine_config.choice.{option}"),
                                    id=f"choice-{field}-{option}",
                                    classes="config-action",
                                )
                    if field == "vision":
                        yield Input(
                            value="0", placeholder=tr("engine_config.placeholder.vision_device"), id="vision-device"
                        )
            yield TextArea("{}", id="config-editor", language="json", soft_wrap=True)

    def render_state(self, state: UiState) -> None:
        """Render discovered configurations and the current draft."""
        app = self.app
        config = getattr(app, "open_config", None)
        directories = tuple(state.settings.engine.config_dirs) if state.settings else ()
        first_visit = self._directories is None
        if self._directories != directories:
            self._directories = directories
            self._scan_configs()
        active = state.settings.engine.active_config if state.settings else None
        if first_visit and config is None and active and Path(active) in self._listed_paths:
            self.post_message(EngineConfigSelect(active))
        for path, row in self._listed_paths.items():
            row.set_selected(bool(active) and path == Path(active))

        editor = self.query_one("#config-editor", TextArea)
        if config is None:
            if not self._new_draft:
                self._new_draft = True
                draft = {
                    "version": 2,
                    "server": {"host": "127.0.0.1", "port": 8080, "more-samplers": "on"},
                    "engine": {},
                    "models": [{}],
                }
                editor.text = json.dumps(draft, indent=2)
                editor.display = False
                self.query_one("#config-form", Vertical).display = True
                self._load_form(draft)
                self.query_one("#config-status", Static).update(tr("engine_config.status.new_draft"))
                self._rendered_path = None
                self._rendered_config_id = None
        elif str(config.path) != self._rendered_path or id(config) != self._rendered_config_id:
            self._new_draft = False
            self._rendered_path = str(config.path)
            self._rendered_config_id = id(config)
            draft_text = getattr(config, "_ui_draft_text", config.to_json())
            editor.text = draft_text
            draft = self._parse_text(draft_text)
            editor.display = draft is None
            self.query_one("#config-form", Vertical).display = draft is not None
            self.query_one("#toggle-json", HotZone).update(
                tr("engine_config.action.structured_form" if draft is None else "engine_config.action.advanced_json")
            )
            if draft is not None:
                self._load_form(draft)
                if (
                    self._selected_path == config.path
                    and state.settings
                    and not app.read_only
                    and str(config.path) != active
                ):
                    engine = state.settings.engine.model_copy(update={"active_config": str(config.path)})
                    self.post_message(SettingsSave(state.settings.model_copy(update={"engine": engine})))
            self._selected_path = None
            issues = getattr(app, "config_issues", config.issues)
            note = "; ".join(f"{item.level}: {item.path or 'config'}: {item.message}" for item in issues)
            if draft is not None:
                self.query_one("#config-status", Static).update(
                    escape(
                        tr(
                            "engine_config.status.loaded",
                            name=config.path.name,
                            note=note or tr("engine_config.status.ready"),
                        )
                    )
                )
        managed = bool(state.engine_managed)
        self._can_restart = managed and state.engine.reachable and state.engine_state not in ("down", "error")
        self.query_one("#config-apply-restart", HotZone).display = self._can_restart and config is not None
        self.query_one("#attached-restart-hint", Static).update(
            "" if managed else tr("engine_config.status.attached_hint")
        )

    def _scan_configs(self) -> None:
        paths = basalt_config.discover_configs([Path(directory) for directory in self._directories or ()])
        for missing in self._listed_paths.keys() - set(paths):
            self._listed_paths.pop(missing).remove()
        for path in paths:
            if path not in self._listed_paths:
                row = ClickableRow(
                    (path.name, str(path.parent)),
                    id=f"config-{self._config_row_number}",
                    message=lambda path=path: self._select_file(path),
                )
                self._listed_paths[path] = row
                self._config_row_number += 1
                self.query_one("#config-list", VerticalScroll).mount(row)
        self.query_one("#config-empty", Static).display = not paths

    def _select_file(self, path: Path) -> EngineConfigSelect:
        self._selected_path = path
        return EngineConfigSelect(str(path))

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        """Handle editor operations while keeping malformed edits local and recoverable."""
        widget_id = event.hot_zone.id
        app = self.app
        if widget_id and widget_id.startswith("choice-"):
            field, option = widget_id.removeprefix("choice-").rsplit("-", 1)
            self._set_choice(field, _CHOICES[field][option])
            self._apply_form()
        elif widget_id == "scan-configs":
            self._scan_configs()
        elif widget_id == "toggle-json":
            editor = self.query_one("#config-editor", TextArea)
            form = self.query_one("#config-form", Vertical)
            advanced = editor.display
            if self._new_draft and not advanced and not self._apply_form():
                return
            if advanced:
                data = self._parse_editor()
                if data is None:
                    return
                self._load_form(data)
            editor.display = not advanced
            form.display = advanced
            event.hot_zone.update(
                tr("engine_config.action.structured_form" if not advanced else "engine_config.action.advanced_json")
            )
        elif widget_id == "reload-config":
            config = getattr(app, "open_config", None)
            if config is not None:
                self.post_message(EngineConfigSelect(str(config.path)))
        elif widget_id in {"save-config", "save-as-config"}:
            if not self.query_one("#config-editor", TextArea).display and not self._apply_form():
                return
            document = self._parse_editor()
            if document is None:
                return
            config = getattr(app, "open_config", None)
            if widget_id == "save-config":
                if config is not None:
                    self.post_message(EngineConfigSave(str(config.path), document))
                    return
                model = self._selected_model(document)
                alias = model.get("alias")
                if not isinstance(alias, str) or not alias.strip() or re.search(r'[<>:"/\\|?*\x00-\x1f]', alias):
                    self.query_one("#config-status", Static).update(tr("engine_config.error.alias"))
                    return
                dirs = app.settings.engine.config_dirs
                weight = Path(str(model.get("model", "")))
                if dirs:
                    directory = Path(dirs[0])
                elif weight.is_absolute():
                    directory = weight.parent
                else:
                    self.query_one("#config-status", Static).update(tr("engine_config.error.no_dir"))
                    return
                target = str(directory / f"{alias.strip()}-Config.json")
            else:
                target = self.query_one("#save-as-path", Input).value.strip().strip('"')
                if not target:
                    self.query_one("#config-status", Static).update(tr("engine_config.error.save_as_path"))
                    return
            if target.lower().endswith(".totals.json"):
                self.query_one("#config-status", Static).update(tr("engine_config.error.totals"))
                return
            self.post_message(EngineConfigSave(target, document, save_as=True))
        elif widget_id == "config-apply-restart":
            self._apply_restart()

    def _parse_editor(self) -> dict[str, Any] | None:
        """Parse the raw editor once and report malformed/non-object JSON inline."""
        return self._parse_text(self.query_one("#config-editor", TextArea).text)

    def _parse_text(self, text: str) -> dict[str, Any] | None:
        """Parse draft text and report malformed/non-object JSON inline."""
        try:
            data: Any = json.loads(text)
        except json.JSONDecodeError as exc:
            self.query_one("#config-status", Static).update(
                escape(tr("engine_config.error.json", line=exc.lineno, column=exc.colno, message=exc.msg))
            )
            return None
        if not isinstance(data, dict):
            self.query_one("#config-status", Static).update(tr("engine_config.error.not_object"))
            return None
        models = data.get("models")
        if not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict):
            self.query_one("#config-status", Static).update(tr("engine_config.error.models"))
            return None
        return data

    def _apply_restart(self) -> None:
        """Persist edited JSON before asking the shell to confirm a managed restart.

        The shell handles config saves and restart confirmation as separate
        messages. Observe the existing ``open_config.loaded_hash`` success signal
        between them so validation, conflict, and write failures cannot restart.
        """
        config = getattr(self.app, "open_config", None)
        if config is None or not self._can_restart:
            return
        if self._restart_save_pending is not None:
            self.query_one("#config-status", Static).update(tr("engine_config.status.saving_before_restart"))
            return
        document = self._parse_editor()
        if document is None:
            return
        errors = [issue for issue in basalt_config.validate_for_save(document) if issue.level == "error"]
        if errors:
            self.query_one("#config-status", Static).update(
                escape("; ".join(f"{issue.path}: {issue.message}" for issue in errors))
            )
            return
        if document == config.data:
            self.post_message(EngineAction("restart"))
            return

        serialized = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        expected_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        self._restart_save_pending = {
            "config": config,
            "expected_hash": expected_hash,
            "screen": self.app.screen,
        }
        self._restart_save_ticks = 0
        self.query_one("#config-status", Static).update(tr("engine_config.status.saving_edited"))
        self.post_message(EngineConfigSave(str(config.path), document))
        self._restart_save_timer = self.set_interval(0.01, self._check_apply_save)

    def _check_apply_save(self) -> None:
        """Continue to the shell's restart confirmation only after a successful disk save."""
        pending = self._restart_save_pending
        timer = self._restart_save_timer
        if pending is None or timer is None:
            return
        config = pending["config"]
        if self.app.open_config is not config:
            self._cancel_apply_save(tr("engine_config.status.restart_cancelled_changed"))
            return
        if config.loaded_hash == pending["expected_hash"]:
            timer.pause()
            self._restart_save_pending = None
            self._restart_save_timer = None
            if not self._can_restart:
                self.query_one("#config-status", Static).update(tr("engine_config.status.saved"))
                return
            self.query_one("#config-status", Static).update(tr("engine_config.status.saved_confirm_restart"))
            self.post_message(EngineAction("restart"))
            return
        if self.app.screen is not pending["screen"]:
            self._cancel_apply_save(tr("engine_config.status.save_failed"))
            return
        self._restart_save_ticks += 1
        if self._restart_save_ticks >= 500:
            self._cancel_apply_save(tr("engine_config.status.save_incomplete"))

    def _cancel_apply_save(self, detail: str) -> None:
        """Stop waiting after a shell error or timeout; never send a restart."""
        if self._restart_save_timer is not None:
            self._restart_save_timer.pause()
        self._restart_save_timer = None
        self._restart_save_pending = None
        self.query_one("#config-status", Static).update(escape(detail))

    def _load_form(self, data: dict[str, Any]) -> None:
        """Populate structured fields from the server, engine, and selected model entry."""
        self._loading_form = True
        server = data.get("server", {})
        engine = data.get("engine", {})
        entry = self._selected_model(data)
        blocks = {"host": server, "port": server, "more-samplers": server, "max-context": engine}
        for key, _label in _FORM_FIELDS:
            block = blocks.get(key, entry)
            value = block.get(key) if isinstance(block, dict) else None
            if key in _CHOICES:
                if key == "more-samplers" and isinstance(block, dict) and key not in block:
                    value = "on"
                self._set_choice(key, value)
                continue
            self.query_one(f"#{_field_id(key)}", Input).value = "" if value is None else str(value)
        self._loading_form = False

    def _set_choice(self, field: str, value: Any) -> None:
        self._choices[field] = value
        for option, candidate in _CHOICES[field].items():
            selected = type(candidate) is type(value) and candidate == value
            if field == "vision" and option == "gpu":
                selected = type(value) is int
                device = self.query_one("#vision-device", Input)
                device.display = selected
                if selected:
                    device.value = str(value)
            self.query_one(f"#choice-{field}-{option}", HotZone).update(
                ("● " if selected else "○ ") + tr(f"engine_config.choice.{option}")
            )

    def _apply_form(self) -> bool:
        """Merge structured controls into the draft, leaving invalid typed values visible."""
        data = self._parse_editor()
        if data is None:
            return False
        server = data.setdefault("server", {})
        engine = data.setdefault("engine", {})
        models = data.get("models")
        if not isinstance(server, dict) or not isinstance(engine, dict) or not isinstance(models, list):
            self.query_one("#config-status", Static).update(tr("engine_config.error.raw_shape"))
            return False
        try:
            values: dict[str, Any] = {}
            for field, _label in _FORM_FIELDS:
                if field in _CHOICES:
                    choice = self._choices[field]
                    if field == "vision" and type(choice) is int:
                        device = self.query_one("#vision-device", Input).value.strip()
                        if not device.isdecimal():
                            raise ValueError(tr("engine_config.error.vision_index"))
                        choice = int(device)
                    values[field] = "" if choice is None else choice
                    continue
                raw = self.query_one(f"#{_field_id(field)}", Input).value.strip()
                if field == "model":
                    raw = raw.strip('"')
                if not raw:
                    value = ""
                elif field == "max-running":
                    if not raw.isdecimal() or not 1 <= int(raw) <= 64:
                        raise ValueError(tr("engine_config.error.max_running"))
                    value: Any = int(raw)
                elif field in {"port", "max-context"}:
                    if not raw.isdecimal() or int(raw) < 1:
                        raise ValueError(tr("engine_config.error.positive_int", field=field))
                    value = int(raw)
                elif field in {"host", "model", "alias"}:
                    value = raw
                else:
                    try:
                        value = json.loads(raw)
                    except json.JSONDecodeError:
                        value = raw
                values[field] = value
        except ValueError as exc:
            self.query_one("#config-status", Static).update(escape(str(exc)))
            return False
        for field, value in values.items():
            target = (
                server
                if field in {"host", "port", "more-samplers"}
                else engine
                if field == "max-context"
                else models[0]
            )
            if value == "" and field != "model":
                target.pop(field, None)
            else:
                target[field] = value
        self.query_one("#config-editor", TextArea).text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        if self.app.open_config is not None:
            setattr(self.app.open_config, "_ui_draft_text", self.query_one("#config-editor", TextArea).text)  # noqa: B010
        self.query_one("#config-status", Static).update(tr("engine_config.status.draft_updated"))
        return True

    def on_input_changed(self, event: Input.Changed) -> None:
        """Keep each structured edit in the single JSON draft as it is typed."""
        if event.input.id == "vision-device" and not self._loading_form and type(self._choices.get("vision")) is int:
            self._apply_form()
            return
        if self._loading_form or not event.input.has_class("config-field") or self._rendered_path is None:
            return
        data = self._parse_editor()
        if data is None:
            return
        field = event.input.id.replace("_", "-")
        blocks = {
            "host": data.get("server", {}),
            "port": data.get("server", {}),
            "more-samplers": data.get("server", {}),
            "max-context": data.get("engine", {}),
        }
        current = blocks.get(field, self._selected_model(data)).get(field)
        if ("" if current is None else str(current)) == event.input.value:
            return
        self._apply_form()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        """Retain advanced edits, including malformed text, across pane re-entry."""
        config = getattr(self.app, "open_config", None)
        if event.text_area.id == "config-editor" and config is not None:
            setattr(config, "_ui_draft_text", event.text_area.text)  # noqa: B010

    def _selected_model(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return the selected model object, or an empty object when the index is unavailable."""
        models = data.get("models", [])
        return models[0] if isinstance(models, list) and len(models) == 1 and isinstance(models[0], dict) else {}


def _field_id(key: str) -> str:
    """Map Basalt's hyphenated config keys to stable Textual IDs."""
    return key.replace("-", "_")


_FORM_FIELDS = (
    ("host", "engine_config.field.host"),
    ("port", "engine_config.field.port"),
    ("model", "engine_config.field.model"),
    ("alias", "engine_config.field.alias"),
    ("max-running", "engine_config.field.max-running"),
    ("vision", "engine_config.field.vision"),
    ("max-context", "engine_config.field.max-context"),
    ("kv-pool", "engine_config.field.kv-pool"),
    ("more-samplers", "engine_config.field.more-samplers"),
    ("grammar", "engine_config.field.grammar"),
    ("gpu", "engine_config.field.gpu"),
    ("gpu-mode", "engine_config.field.gpu-mode"),
    ("reasoning-effort", "engine_config.field.reasoning-effort"),
)
