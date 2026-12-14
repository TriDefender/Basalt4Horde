"""Live view of the derived Horde model card and its safe, message-based controls."""

from __future__ import annotations

import json
import re
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, Static

from basalt_worker.i18n import tr
from basalt_worker.tui.messages import CardOverride
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import HotZone

__all__ = ["ModelCardPane"]

_AUTO_VALUES: dict[str, Any] = {
    "model_name": None,
    "max_length": None,
    "threads": None,
    "prompt_jobs": True,
    "chat_jobs": True,
    "image_transports": None,
    "tools_max_temperature": None,
    "priority_usernames": [],
}
_FIELD_NAMES = (
    "models",
    "model_id",
    "max_context_length",
    "max_length",
    "threads",
    "chat_jobs",
    "prompt_jobs",
    "chat_features",
    "chat_limits",
    "image_transports",
    "priority_usernames",
)
#: The editable declarations: ``(the field's name in the settings and the card,
#: the value kind the input parses)``. Labels are ``model_card.field.<field>`` keys.
_EDITABLE_FIELDS: tuple[tuple[str, str], ...] = (
    ("model_name", "text"),
    ("max_length", "integer"),
    ("image_transports", "list"),
    ("priority_usernames", "list"),
    ("tools_max_temperature", "number"),
)
_SWITCH_FIELDS = ("prompt_jobs", "chat_jobs")


def _plain(value: Any) -> str:
    """Stable, compact field rendering that remains readable for long values."""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _source(value: str) -> str:
    if value in {"default", "engine", "probe", "user", "horde"}:
        return tr(f"model_card.source.{value}")
    return value


def _suggestions(note: str) -> list[str]:
    match = re.search(r"suggestions:\s*(.*)", note)
    return [item.strip() for item in match.group(1).split(",") if item.strip()] if match else []


class ModelCardPane(Pane):
    """Show provenance, notes, editable declarations, suggestions and the exact pop preview."""

    NAME = "model_card"
    TITLE = "Model card"
    DEFAULT_CSS = """
    #card-scroll { height: 1fr; min-height: 0; }
    .card-control { height: auto; margin-bottom: 1; }
    .card-control .field-label { height: auto; min-height: 1; }
    #card-current-max_length { height: auto; }
    .card-control Input { height: 3; min-height: 3; border: round $border; padding: 0 1; }
    .card-control Input:focus { border: heavy $accent; }
    .card-control HotZone { height: 3; }
    .card-edit-row { height: 3; }
    .card-edit-row Input { width: 4fr; min-width: 0; }
    .card-edit-row HotZone { width: 1fr; min-width: 0; }
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._state: UiState | None = None
        self._drafts: dict[str, str] = {}
        self._pending_commits: set[str] = set()
        self._syncing_inputs = False
        self._settings_initialized = False
        self._awaiting_rebuild = False

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title")
        with VerticalScroll(id="card-scroll"):
            yield Static(tr("model_card.empty"), classes="muted", id="card-empty")
            yield Static("", id="card-status")
            yield Static("", id="card-fields", markup=False)
            yield Static(tr("model_card.edit_title"), classes="section-title", id="card-edit-title")
            for field, _kind in _EDITABLE_FIELDS:
                with Vertical(id=f"card-control-{field}", classes="card-control"):
                    yield Static(tr(f"model_card.field.{field}"), classes="muted field-label")
                    if field == "max_length":
                        yield Static("", id="card-current-max_length", classes="muted")
                    with Horizontal(classes="card-edit-row"):
                        yield Input(id=f"card-input-{field}")
                        yield HotZone(
                            tr("model_card.apply"),
                            id=f"card-apply-{field}",
                            message=lambda name=field: self._input_message(name),
                        )
                        yield HotZone(
                            tr("model_card.auto"),
                            id=f"card-auto-{field}",
                            message=lambda name=field: self._auto_message(name),
                        )
            yield Static(tr("model_card.suggestions_title"), classes="section-title", id="card-suggestions-title")
            for index in range(5):
                yield HotZone(
                    "",
                    id=f"card-suggestion-{index}",
                    classes="card-suggestion",
                    disabled=True,
                    message=lambda i=index: self._suggestion_message(i),
                )
            yield Static(tr("model_card.preview_title"), classes="section-title", id="card-preview-title")
            yield Static("", id="card-preview", markup=False)
            yield HotZone(tr("model_card.reset"), id="card-reset")

    def on_mount(self) -> None:
        self._refresh_content()

    def render_state(self, state: UiState) -> None:
        previous = self._state
        if previous is not None and self._pending_commits and state.settings != previous.settings:
            self._awaiting_rebuild = True
        if (
            self._awaiting_rebuild
            and previous is not None
            and (state.card is not previous.card or state.card_preview != previous.card_preview)
        ):
            self._awaiting_rebuild = False
        self._state = state
        self._refresh_content()

    def _refresh_content(self) -> None:
        if self._state is None or not self.is_mounted:
            return
        state = self._state
        card = state.card
        if not self._settings_initialized and state.settings is not None:
            self._syncing_inputs = True
            for field, _kind in _EDITABLE_FIELDS:
                self._set_input(field, getattr(state.settings.card, field, None))
            self._syncing_inputs = False
            self._settings_initialized = True
        elif state.settings is not None and self._pending_commits:
            self._syncing_inputs = True
            for field in self._pending_commits:
                if field in {name for name, _kind in _EDITABLE_FIELDS}:
                    self._set_input(field, getattr(state.settings.card, field, None))
            self._syncing_inputs = False
            self._pending_commits.clear()
        self.query_one("#card-empty", Static).display = card is None
        status_segments = [
            tr(
                "model_card.status.readiness",
                status=tr("model_card.status.ready" if state.card_ready else "model_card.status.not_ready"),
            )
        ]
        if state.card_reason:
            status_segments.append(state.card_reason)
        if state.horde_stale:
            status_segments.append(tr("model_card.status.stale"))
        if self._awaiting_rebuild:
            status_segments.append(tr("model_card.status.awaiting"))
        self.query_one("#card-status", Static).update(" · ".join(status_segments))
        lines: list[str] = []
        for name in _FIELD_NAMES:
            field = card.fields.get(name) if card else None
            if field is None:
                continue
            note = f" · {field.note}" if field.note else ""
            label = tr("model_card.field.context_length") if name == "max_context_length" else name
            lines.append(f"{label}: {_plain(field.value)}  [{_source(field.source)}]{note}")
        for name in _SWITCH_FIELDS:
            if card and name in card.fields:
                preference = getattr(state.settings.card, name) if state.settings is not None else None
                effective = bool(card.fields[name].value)
                label = tr("model_card.jobs.chat") if name == "chat_jobs" else tr("model_card.jobs.prompt")
                preference_text = (
                    tr("model_card.jobs.on")
                    if preference is True
                    else tr("model_card.jobs.off")
                    if preference is False
                    else tr("model_card.auto")
                )
                effective_text = tr("model_card.jobs.available") if effective else tr("model_card.jobs.unavailable")
                lines.append(
                    tr("model_card.jobs.line", label=label, preference=preference_text, effective=effective_text)
                )
                full_label = (
                    tr("model_card.jobs.chat_full") if name == "chat_jobs" else tr("model_card.jobs.prompt_full")
                )
                self._ensure_action(f"card-override-{name}", tr("model_card.jobs.change", label=full_label), name)
        self.query_one("#card-fields", Static).update("\n".join(lines) or tr("model_card.fields.none"))
        max_length_field = card.fields.get("max_length") if card else None
        current_max_length = (
            tr("model_card.current.unavailable")
            if max_length_field is None
            else tr(
                "model_card.current.value",
                value=_plain(max_length_field.value),
                source=_source(max_length_field.source),
            )
        )
        self.query_one("#card-current-max_length", Static).update(current_max_length)
        model_field = card.fields.get("models") if card else None
        suggestions = _suggestions(model_field.note) if model_field else []
        self.query_one("#card-suggestions-title").display = bool(suggestions)
        for index in range(5):
            zone = self.query_one(f"#card-suggestion-{index}", HotZone)
            zone.display = index < len(suggestions)
            if zone.display:
                zone.update(tr("model_card.suggestion.apply", value=suggestions[index]))
                zone.disabled = False
            else:
                zone.update("")
                zone.disabled = True
        preview = json.dumps(state.card_preview, ensure_ascii=False, indent=2, sort_keys=True)
        self.query_one("#card-preview", Static).update(preview or tr("model_card.preview.none"))

    def _ensure_action(self, widget_id: str, label: str, field: str) -> None:
        existing = self.query(f"#{widget_id}")
        if existing:
            existing.first().update(label)
            return
        hot_zone = HotZone(label, id=widget_id, message=lambda: self._override_message(field))
        self.query_one("#card-scroll", VerticalScroll).mount(hot_zone, before=self.query_one("#card-suggestions-title"))

    def _set_input(self, field: str, value: Any) -> None:
        text = "" if value is None else ", ".join(map(str, value)) if isinstance(value, list) else str(value)
        self._drafts[field] = text
        if self.is_mounted:
            self.query_one(f"#card-input-{field}", Input).value = text

    def _input_message(self, field: str) -> CardOverride:
        """Parse one typed value and defer canonicalizing its draft until settings save succeeds."""
        text = self.query_one(f"#card-input-{field}", Input).value.strip()
        kind = next(kind for name, kind in _EDITABLE_FIELDS if name == field)
        if field in {"max_length", "max_context_length", "threads", "tools_max_temperature"} and not text:
            value: Any = None
        elif kind == "list":
            value = [part.strip() for part in text.split(",") if part.strip()] or None
        elif field == "model_name":
            value = text or None
        else:
            value = text
        self._pending_commits.add(field)
        return CardOverride(field, value)

    def _auto_message(self, field: str) -> CardOverride:
        self._pending_commits.add(field)
        return CardOverride(field, _AUTO_VALUES[field])

    def _override_message(self, field: str) -> CardOverride:
        """Toggle the latest value, not a value captured from a potentially stale render."""
        self._pending_commits.add(field)
        enabled = getattr(self._state.settings.card, field) if self._state and self._state.settings else True
        return CardOverride(field, not enabled)

    def _suggestion_message(self, index: int) -> CardOverride:
        """Build a message from the current suggestion list instead of stale widget text."""
        field = self._state.card.fields.get("models") if self._state and self._state.card else None
        suggestions = _suggestions(field.note) if field else []
        self._pending_commits.add("model_name")
        return CardOverride("model_name", suggestions[index] if index < len(suggestions) else None)

    def on_input_changed(self, event: Input.Changed) -> None:
        """Retain draft text and avoid overwriting it on an unrelated engine/card refresh."""
        field = (event.input.id or "").removeprefix("card-input-")
        if field in {name for name, _kind in _EDITABLE_FIELDS} and not self._syncing_inputs:
            self._drafts[field] = event.value
            self._pending_commits.discard(field)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        field = (event.input.id or "").removeprefix("card-input-")
        if field in {name for name, _kind in _EDITABLE_FIELDS}:
            self.post_message(self._input_message(field))

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        zone = event.hot_zone
        if zone.id == "card-reset":
            for field in _AUTO_VALUES:
                self.post_message(CardOverride(field, _AUTO_VALUES[field]))
