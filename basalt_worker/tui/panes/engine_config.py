"""Basalt configuration editor and weights browser."""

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
from basalt_worker.tui.messages import EngineAction, EngineConfigSave, EngineConfigSelect
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone

__all__ = ["EngineConfigPane"]

_BOOLEAN_CHOICES = {"default": None, "on": True, "off": False}
_CHOICES = {
    "kv-pool": _BOOLEAN_CHOICES,
    "grammar": _BOOLEAN_CHOICES,
    "more-samplers": {"on": "on", "off": "off"},
    "vision": {"default": None, "off": "off", "dynamic": "dynamic", "cpu": "cpu", "gpu": 0},
}


class EngineConfigPane(Pane):
    """Edit Basalt JSON configs safely and assign discovered weights to model entries."""

    NAME = "engine_config"
    TITLE = "Engine config & weights"
    DEFAULT_CSS = """
    #config-editor { height: 1fr; min-height: 6; }
    #pane-body { height: 1fr; }
    #config-scroll, #weights-scroll { width: 1fr; height: 1fr; min-height: 0; }
    #config-list, #weights-list { height: auto; max-height: 8; }
    .config-action { width: 1fr; }
    #config-status { height: auto; }
    .config-field { height: 3; }
    #config-form { height: auto; }
    #config-form-title { height: 1; }
    #max_running { border: round $border; }
    #config-editor { min-height: 8; }
    #save-as-path, #model-index { height: 3; }
    #attached-restart-hint { height: auto; }
    #apply-restart { width: 1fr; }
    .weight-entry { height: auto; }
    .weight-entry .weight-use { height: 3; }
    .weight-entry .weight-add { height: 1; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._rendered_path: str | None = None
        self._rendered_config_id: int | None = None
        self._listed_paths: set[Path] = set()
        self._config_row_number = 0
        self._listed_weights: tuple[Path, ...] | None = None
        self._engine_managed = False
        self._restart_save_pending: dict[str, Any] | None = None
        self._restart_save_timer: Timer | None = None
        self._restart_save_ticks = 0
        self._loading_form = False
        self._choices: dict[str, Any] = {}
        self._new_draft = False

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE, classes="section-title", id="pane-title")
        with Horizontal(id="pane-body"):
            with VerticalScroll(id="config-scroll", classes="scroll"):
                yield HotZone("Apply & restart", id="config-apply-restart", classes="config-action")
                yield Static("", id="attached-restart-hint", classes="muted")
                yield Static("Config files", classes="muted")
                yield Static("No configs found in configured directories.", id="config-empty", classes="muted")
                yield VerticalScroll(id="config-list", classes="scroll")
                with Horizontal(classes="row"):
                    yield HotZone("Scan weights", id="scan-weights", classes="config-action")
                    yield HotZone("Reload", id="reload-config", classes="config-action")
                with Horizontal(classes="row"):
                    yield HotZone("Save", id="save-config", classes="config-action")
                    yield HotZone("Save as", id="save-as-config", classes="config-action")
                    yield HotZone("Advanced JSON", id="toggle-json", classes="config-action")
                yield Input(value="0", placeholder="Model entry index", id="model-index")
                yield Static("Save: <model alias>-Config.json · Custom path for Save as:", classes="muted")
                yield Input(placeholder="Full path to the .json file", id="save-as-path")
                yield Static("Select a config or create one below.", id="config-status", classes="muted")
                yield Static("Structured settings · first model entry", id="config-form-title", classes="section-title")
                with Vertical(id="config-form"):
                    for field, label in _FORM_FIELDS:
                        if field not in _CHOICES:
                            yield Input(placeholder=label, id=_field_id(field), classes="config-field")
                            continue
                        yield Static(label, classes="muted")
                        options = list(_CHOICES[field])
                        for start in range(0, len(options), 3):
                            with Horizontal(classes="row"):
                                for option in options[start : start + 3]:
                                    yield HotZone(
                                        option.title(), id=f"choice-{field}-{option}", classes="config-action"
                                    )
                        if field == "vision":
                            yield Input(value="0", placeholder="Vision GPU index", id="vision-device")
                yield TextArea("{}", id="config-editor", language="json", soft_wrap=True)
            with VerticalScroll(id="weights-scroll", classes="scroll"):
                yield Static("Weights · choose model entry in JSON first", classes="muted")
                yield VerticalScroll(id="weights-list", classes="scroll")

    def render_state(self, state: UiState) -> None:
        """Render available config files, the open document and last scanned weights."""
        app = self.app
        config = getattr(app, "open_config", None)
        config_list = self.query_one("#config-list", VerticalScroll)
        directories = state.settings.engine.config_dirs if state.settings else []
        paths: set[Path] = set()
        for directory in directories:
            paths.update(Path(directory).glob("*.json"))
        if config is not None:
            paths.add(config.path)
        new_paths = sorted(paths - self._listed_paths)
        if new_paths:
            self.query_one("#config-empty", Static).display = False
            for path in new_paths:
                self._listed_paths.add(path)
                config_list.mount(
                    ClickableRow(
                        (path.name, path.parent.name),
                        id=f"config-{self._config_row_number}",
                        message=lambda path=path: EngineConfigSelect(str(path)),
                    )
                )
                self._config_row_number += 1
        elif not self._listed_paths:
            self.query_one("#config-empty", Static).display = True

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
                self.query_one("#config-status", Static).update(
                    "New config: enter a model file and alias. Save uses <alias>-Config.json."
                )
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
            self.query_one("#toggle-json", HotZone).label = "Structured form" if draft is None else "Advanced JSON"
            if draft is not None:
                self._load_form(draft)
            issues = getattr(app, "config_issues", config.issues)
            note = "; ".join(f"{item.level}: {item.path or 'config'}: {item.message}" for item in issues)
            self.query_one("#config-status", Static).update(
                escape(f"Loaded {config.path.name} · {note or 'Ready; max-running changes apply at launch.'}")
            )
        managed = bool(state.engine_managed)
        self._engine_managed = managed
        self.query_one("#config-apply-restart", HotZone).display = managed
        self.query_one("#attached-restart-hint", Static).update(
            "" if managed else "Attached mode: save config edits, then restart Basalt manually to apply them."
        )

        weights_list = self.query_one("#weights-list", VerticalScroll)
        weights = getattr(app, "weights", [])
        weight_paths = tuple(weight.path for weight in weights)
        if weight_paths != self._listed_weights:
            self._listed_weights = weight_paths
            for child in list(weights_list.children):
                child.remove()
            if not weights:
                weights_list.mount(Static("No weights scanned yet.", classes="muted"))
            else:
                for index, weight in enumerate(weights):
                    weights_list.mount(
                        Vertical(
                            ClickableRow(
                                (weight.path.name, f"{weight.size:,} bytes", f"mtime {weight.mtime:.0f}", "Assign"),
                                id=f"weight-{index}",
                                classes="weight-use",
                            ),
                            HotZone("Add entry as model", id=f"weight-add-{index}", classes="weight-add"),
                            classes="weight-entry",
                        )
                    )

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        """Handle editor operations while keeping malformed edits local and recoverable."""
        widget_id = event.hot_zone.id
        app = self.app
        if widget_id and widget_id.startswith("choice-"):
            field, option = widget_id.removeprefix("choice-").rsplit("-", 1)
            self._set_choice(field, _CHOICES[field][option])
            self._apply_form()
        elif widget_id == "scan-weights":
            self.post_message(EngineAction("rescan_weights"))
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
            event.hot_zone.label = "Structured form" if not advanced else "Advanced JSON"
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
                model = self._selected_model(document)
                alias = model.get("alias")
                if not isinstance(alias, str) or not alias.strip() or re.search(r'[<>:"/\\|?*\x00-\x1f]', alias):
                    self.query_one("#config-status", Static).update(
                        "Enter a filename-safe model alias, or use Save as."
                    )
                    return
                dirs = app.settings.engine.config_dirs
                weight = Path(str(model.get("model", "")))
                if config:
                    directory = config.path.parent
                elif dirs:
                    directory = Path(dirs[0])
                elif weight.is_absolute():
                    directory = weight.parent
                else:
                    self.query_one("#config-status", Static).update(
                        "Set a config directory, use an absolute model path, or use Save as."
                    )
                    return
                target = str(directory / f"{alias.strip()}-Config.json")
            else:
                target = self.query_one("#save-as-path", Input).value.strip().strip('"')
                if not target:
                    self.query_one("#config-status", Static).update("Enter a path for Save as.")
                    return
            self.post_message(EngineConfigSave(target, document, save_as=True))
        elif widget_id == "config-apply-restart":
            self._apply_restart()
        elif widget_id and widget_id.startswith("weight-add-"):
            self._add_weight_entry(widget_id)
        elif widget_id and widget_id.startswith("weight-"):
            config = getattr(app, "open_config", None)
            weights = getattr(app, "weights", [])
            if not weights:
                return
            try:
                index = int(widget_id.removeprefix("weight-"))
                weight = weights[index]
            except (ValueError, IndexError):
                return
            data = self._parse_editor()
            if data is None:
                return
            models = data.get("models")
            if not isinstance(models, list):
                self.query_one("#config-status", Static).update("The models value must be a JSON array.")
                return
            try:
                model_index = int(self.query_one("#model-index", Input).value)
                if not 0 <= model_index < len(models):
                    raise ValueError(f"Model index must be between 0 and {max(0, len(models) - 1)}.")
                entry = models[model_index]
                if not isinstance(entry, dict):
                    raise ValueError(f"models[{model_index}] must be an object.")
                entry["model"] = (
                    basalt_config.relative_model_path(config.path, weight.path) if config else str(weight.path)
                )
            except (ValueError, TypeError, AttributeError) as exc:
                self.query_one("#config-status", Static).update(escape(str(exc)))
                return
            self.query_one("#config-editor", TextArea).text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            self._load_form(data)
            self.query_one("#config-status", Static).update(
                escape(f"Assigned {weight.path.name} to model {model_index + 1}; Save to write changes.")
            )

    def _parse_editor(self) -> dict[str, Any] | None:
        """Parse the raw editor once and report malformed/non-object JSON inline."""
        return self._parse_text(self.query_one("#config-editor", TextArea).text)

    def _parse_text(self, text: str) -> dict[str, Any] | None:
        """Parse draft text and report malformed/non-object JSON inline."""
        try:
            data: Any = json.loads(text)
        except json.JSONDecodeError as exc:
            self.query_one("#config-status", Static).update(
                escape(f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}")
            )
            return None
        if not isinstance(data, dict):
            self.query_one("#config-status", Static).update("Config JSON must be one object.")
            return None
        return data

    def _apply_restart(self) -> None:
        """Persist edited JSON before asking the shell to confirm a managed restart.

        The frozen shell handles config saves and restart confirmation as separate
        messages. Observe the existing ``open_config.loaded_hash`` success signal
        between them so validation, conflict, and write failures cannot restart.
        """
        config = getattr(self.app, "open_config", None)
        if config is None or not self._engine_managed:
            return
        if self._restart_save_pending is not None:
            self.query_one("#config-status", Static).update("Saving config before restart…")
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
        self.query_one("#config-status", Static).update("Saving edited config before restart…")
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
            self._cancel_apply_save("Selected config changed; restart cancelled.")
            return
        if config.loaded_hash == pending["expected_hash"]:
            timer.pause()
            self._restart_save_pending = None
            self._restart_save_timer = None
            self.query_one("#config-status", Static).update("Config saved; confirm to restart Basalt.")
            self.post_message(EngineAction("restart"))
            return
        if self.app.screen is not pending["screen"]:
            self._cancel_apply_save("Config save failed; restart was not requested.")
            return
        self._restart_save_ticks += 1
        if self._restart_save_ticks >= 500:
            self._cancel_apply_save("Config save did not complete; restart was not requested.")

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
        models = data.get("models", [])
        try:
            index = int(self.query_one("#model-index", Input).value or "0")
        except ValueError:
            index = 0
        entry = (
            models[index]
            if isinstance(models, list) and 0 <= index < len(models) and isinstance(models[index], dict)
            else {}
        )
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
        self.query_one("#config-form-title", Static).update(f"Structured settings · model entry {index}")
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
            self.query_one(f"#choice-{field}-{option}", HotZone).label = ("● " if selected else "○ ") + option.title()

    def _apply_form(self) -> bool:
        """Merge structured controls into the draft, leaving invalid typed values visible."""
        data = self._parse_editor()
        if data is None:
            return False
        server = data.setdefault("server", {})
        engine = data.setdefault("engine", {})
        models = data.get("models")
        if not isinstance(server, dict) or not isinstance(engine, dict) or not isinstance(models, list):
            self.query_one("#config-status", Static).update("Raw JSON needs object server/engine and array models.")
            return False
        model_index_text = self.query_one("#model-index", Input).value.strip()
        try:
            model_index = int(model_index_text)
            if not 0 <= model_index < len(models) or not isinstance(models[model_index], dict):
                raise ValueError("Choose an existing model entry index.")
            values: dict[str, Any] = {}
            for field, _label in _FORM_FIELDS:
                if field in _CHOICES:
                    choice = self._choices[field]
                    if field == "vision" and type(choice) is int:
                        device = self.query_one("#vision-device", Input).value.strip()
                        if not device.isdecimal():
                            raise ValueError("Enter a non-negative Vision GPU index.")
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
                        raise ValueError("max-running must be an integer from 1 to 64.")
                    value: Any = int(raw)
                elif field in {"port", "max-context"}:
                    if not raw.isdecimal() or int(raw) < 1:
                        raise ValueError(f"{field} must be a positive integer.")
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
                else models[model_index]
            )
            if value == "" and field != "model":
                target.pop(field, None)
            else:
                target[field] = value
        self.query_one("#config-editor", TextArea).text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        if self.app.open_config is not None:
            setattr(self.app.open_config, "_ui_draft_text", self.query_one("#config-editor", TextArea).text)  # noqa: B010
        self.query_one("#config-status", Static).update("Draft updated; Save to validate and write.")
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
        try:
            index = int(self.query_one("#model-index", Input).value or "0")
        except ValueError:
            return {}
        if isinstance(models, list) and 0 <= index < len(models) and isinstance(models[index], dict):
            return models[index]
        return {}

    def _add_weight_entry(self, widget_id: str) -> None:
        """Append a scanned weight as a new model entry in the editor, without saving."""
        config = getattr(self.app, "open_config", None)
        weights = getattr(self.app, "weights", [])
        try:
            index = int(widget_id.removeprefix("weight-add-"))
            weight = weights[index]
        except (ValueError, IndexError):
            return
        data = self._parse_editor()
        if data is None:
            return
        models = data.get("models")
        if not isinstance(models, list):
            self.query_one("#config-status", Static).update("The models value must be a JSON array.")
            return
        entry_index = len(models)
        models.append(
            {"model": basalt_config.relative_model_path(config.path, weight.path) if config else str(weight.path)}
        )
        self.query_one("#model-index", Input).value = str(entry_index)
        self.query_one("#config-editor", TextArea).text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        self._load_form(data)
        self.query_one("#config-status", Static).update(
            escape(f"Added {weight.path.name} as model entry {entry_index}; Save to write changes.")
        )


def _field_id(key: str) -> str:
    """Map Basalt's hyphenated config keys to stable Textual IDs."""
    return key.replace("-", "_")


_FORM_FIELDS = (
    ("host", "Server host"),
    ("port", "Server port"),
    ("model", "Model file"),
    ("alias", "Model alias"),
    ("max-running", "Max running (1–64)"),
    ("vision", "Vision"),
    ("max-context", "Max context"),
    ("kv-pool", "KV pool"),
    ("more-samplers", "More samplers"),
    ("grammar", "Grammar"),
    ("gpu", "GPU"),
    ("gpu-mode", "GPU mode"),
    ("reasoning-effort", "Reasoning effort"),
)
