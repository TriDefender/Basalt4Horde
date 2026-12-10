"""Live view of the derived Horde model card and its safe, message-based controls."""

from __future__ import annotations

import json
import re
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Checkbox, Input, Static

from basalt_worker.tui.messages import CardOverride
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import HotZone

__all__ = ["ModelCardPane"]

_OVERRIDES: dict[str, tuple[Any, ...]] = {
    "model_name": ("",),
    "max_length": (8192, 16, 512, 2048),
    "threads": (1, 2, 4),
    "prompt_jobs": (False, True),
    "chat_jobs": (False, True),
    "vision": ("off", "on", "auto"),
    "prompt_overflow_refused": ("off", "on", "auto"),
    "chat_features": ([],),
    "image_transports": ([],),
    "tools_max_temperature": (0.0,),
    "priority_usernames": ([],),
}
_AUTO_VALUES: dict[str, Any] = {
    "model_name": None,
    "max_length": None,
    "threads": None,
    "prompt_jobs": True,
    "chat_jobs": True,
    "vision": "auto",
    "prompt_overflow_refused": "auto",
    "chat_features": None,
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
_CHAT_FEATURES = (
    ("seed", "Seed · repeatable random generation"),
    ("presence_penalty", "Presence penalty · discourage repeated topics"),
    ("frequency_penalty", "Frequency penalty · discourage repeated wording"),
    ("vision", "Vision · understand images"),
    ("tools", "Tools · call functions"),
    ("json_object", "JSON object · structured JSON output"),
    ("json_schema", "JSON schema · schema-constrained output"),
    ("tools_with_response_format", "Tools + response format · combine both"),
    ("reasoning_effort", "Reasoning effort · control reasoning depth"),
    ("tool_choice_enforced", "Enforced tool choice · require selected tool"),
    ("single_tool_call_enforced", "Single tool call · enforce one call at a time"),
    ("structured_output_enforced", "Structured output · enforce output format"),
    ("prompt_overflow_refused", "Prompt overflow refusal · reject oversized prompts"),
)
_EDITABLE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("model_name", "Advertised model name", "text"),
    ("max_length", "Maximum output tokens (1–16,384)", "integer"),
    ("image_transports", "Image transports (comma-separated; blank = auto)", "list"),
    ("priority_usernames", "Priority usernames (comma-separated)", "list"),
    ("tools_max_temperature", "Tools maximum temperature", "number"),
)
_CARD_CHOICES = {"prompt_overflow_refused": "Refuse oversized prompts"}
_SWITCH_FIELDS = ("prompt_jobs", "chat_jobs")


def _plain(value: Any) -> str:
    """Stable, compact field rendering that remains readable for long values."""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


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
    .card-choice-row { height: 3; }
    .card-choice-row HotZone { width: 1fr; }
    .chat-feature { height: 3; min-height: 3; }
    #card-feature-note { height: auto; margin-bottom: 1; }
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._state: UiState | None = None
        self._drafts: dict[str, str] = {}
        self._pending_commits: set[str] = set()
        self._syncing_inputs = False
        self._settings_initialized = False
        self._awaiting_rebuild = False
        self._feature_sync_events: set[str] = set()
        self._observed_features: set[str] = set()

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE, classes="section-title", id="pane-title")
        with VerticalScroll(id="card-scroll"):
            yield Static("No model card has been derived yet.", classes="muted", id="card-empty")
            yield Static("", id="card-status")
            yield Static("", id="card-fields")
            yield Static("Editable overrides", classes="section-title", id="card-edit-title")
            yield Static(
                "Chat features · detected from the running engine. Uncheck a supported feature to stop advertising it; use Auto to restore detection.",
                classes="muted",
                id="card-feature-note",
            )
            for feature, label in _CHAT_FEATURES:
                yield Checkbox(label, id=f"card-feature-{feature}", classes="chat-feature")
            yield HotZone(
                "Auto · chat_features",
                id="card-auto-chat_features",
                message=lambda: self._auto_message("chat_features"),
            )
            for field, label, _kind in _EDITABLE_FIELDS:
                with Vertical(id=f"card-control-{field}", classes="card-control"):
                    yield Static(label, classes="muted field-label")
                    if field == "max_length":
                        yield Static("", id="card-current-max_length", classes="muted")
                    with Horizontal(classes="card-edit-row"):
                        yield Input(id=f"card-input-{field}")
                        yield HotZone(
                            "Apply", id=f"card-apply-{field}", message=lambda name=field: self._input_message(name)
                        )
                        yield HotZone(
                            "Auto", id=f"card-auto-{field}", message=lambda name=field: self._auto_message(name)
                        )
            for field, label in _CARD_CHOICES.items():
                yield Static(label, classes="muted")
                with Horizontal(classes="card-choice-row"):
                    for option in ("auto", "on", "off"):
                        yield HotZone(
                            option.title(),
                            id=f"card-{option}-{field}",
                            message=lambda f=field, v=option: CardOverride(f, v),
                        )
            yield Static("Model name suggestions", classes="section-title", id="card-suggestions-title")
            yield Static("", id="card-suggestions")
            for index in range(5):
                yield HotZone(
                    "",
                    id=f"card-suggestion-{index}",
                    classes="card-suggestion",
                    disabled=True,
                    message=lambda i=index: self._suggestion_message(i),
                )
            yield Static("Pop body preview", classes="section-title", id="card-preview-title")
            yield Static("", id="card-preview")
            yield HotZone("Refresh card data", id="card-refresh")
            yield HotZone("Reset all card overrides", id="card-reset")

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
        for field in _CARD_CHOICES:
            selected = getattr(state.settings.card, field) if state.settings else "auto"
            for option in ("auto", "on", "off"):
                self.query_one(f"#card-{option}-{field}", HotZone).label = (
                    "● " if option == selected else "○ "
                ) + option.title()
        card = state.card
        observed_field = card.fields.get("chat_features") if card else None
        if observed_field is not None and observed_field.source != "user":
            self._observed_features = set(observed_field.value)
        if not self._settings_initialized and state.settings is not None:
            self._syncing_inputs = True
            for field, _label, _kind in _EDITABLE_FIELDS:
                self._set_input(field, getattr(state.settings.card, field, None))
            self._sync_feature_checks()
            self._syncing_inputs = False
            self._settings_initialized = True
        elif state.settings is not None and self._pending_commits:
            self._syncing_inputs = True
            for field in self._pending_commits:
                if field in {name for name, _label, _kind in _EDITABLE_FIELDS}:
                    self._set_input(field, getattr(state.settings.card, field, None))
            if "chat_features" in self._pending_commits:
                self._sync_feature_checks()
            self._syncing_inputs = False
            self._pending_commits.clear()
        self.query_one("#card-empty", Static).display = card is None
        self.query_one("#card-status", Static).update(
            f"Readiness: {'READY' if state.card_ready else 'NOT READY'}"
            + (f" · {state.card_reason}" if state.card_reason else "")
            + (" · Horde facts stale; suggestions may be outdated." if state.horde_stale else "")
            + (
                " · Override saved; waiting for runtime card rebuild. Preview shows the last advertised body."
                if self._awaiting_rebuild
                else ""
            )
        )
        lines: list[str] = []
        for name in _FIELD_NAMES:
            field = card.fields.get(name) if card else None
            if field is None:
                continue
            note = f" · {field.note}" if field.note else ""
            label = "Context length · read-only" if name == "max_context_length" else name
            lines.append(f"{label}: {_plain(field.value)}  [{field.source}]{note}")
        for name in _SWITCH_FIELDS:
            if card and name in card.fields:
                preference = getattr(state.settings.card, name) if state.settings is not None else None
                effective = bool(card.fields[name].value)
                label = "Chat" if name == "chat_jobs" else "Prompt"
                preference_text = "On" if preference is True else "Off" if preference is False else "Auto"
                lines.append(
                    f"{label} jobs · preference {preference_text} · effective {'available' if effective else 'unavailable'}"
                )
                label = "Chat jobs" if name == "chat_jobs" else "Prompt jobs"
                self._ensure_action(f"card-override-{name}", f"Change {label} preference", name)
        self.query_one("#card-fields", Static).update("\n".join(lines) or "No advertised fields.")
        max_length_field = card.fields.get("max_length") if card else None
        current_max_length = (
            "Current advertised value: unavailable"
            if max_length_field is None
            else f"Current advertised value: {_plain(max_length_field.value)} tokens · {max_length_field.source}"
        )
        self.query_one("#card-current-max_length", Static).update(current_max_length)
        for feature, _label in _CHAT_FEATURES:
            checkbox = self.query_one(f"#card-feature-{feature}", Checkbox)
            checkbox.disabled = feature == "vision" or feature not in self._observed_features
            if feature == "vision":
                supported = bool(card and card.get("vision"))
                if checkbox.value != supported:
                    self._feature_sync_events.add(feature)
                    checkbox.value = supported
        self.query_one("#card-suggestions", Static).update("")
        model_field = card.fields.get("models") if card else None
        suggestions = _suggestions(model_field.note) if model_field else []
        for index in range(5):
            zone = self.query_one(f"#card-suggestion-{index}", HotZone)
            if index < len(suggestions):
                zone.update(f"Apply suggestion · {suggestions[index]}")
                zone.disabled = False
            else:
                zone.update("")
                zone.disabled = True
        preview = json.dumps(state.card_preview, ensure_ascii=False, indent=2, sort_keys=True)
        self.query_one("#card-preview", Static).update(preview or "No pop body preview available.")

    def _is_overridden(self, name: str) -> bool:
        """Use persisted settings, not potentially stale card provenance, for toggle state."""
        settings = self._state.settings if self._state else None
        if settings is None:
            return False
        value = getattr(settings.card, name, None)
        if name in {"prompt_jobs", "chat_jobs"}:
            return value != {"prompt_jobs": True, "chat_jobs": True}[name]
        if name in {"vision", "prompt_overflow_refused"}:
            return value != "auto"
        if name in {"chat_features", "image_transports", "tools_max_temperature"}:
            return value is not None
        if name == "priority_usernames":
            return bool(value)
        return value is not None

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

    def _sync_feature_checks(self) -> None:
        """Render the observed feature set without replacing an in-progress choice."""
        settings = self._state.settings if self._state else None
        override = settings.card.chat_features if settings else None
        card = self._state.card if self._state else None
        feature_field = card.fields.get("chat_features") if card else None
        selected = set(override) if override is not None else set(feature_field.value) if feature_field else set()
        for feature, _label in _CHAT_FEATURES:
            checkbox = self.query_one(f"#card-feature-{feature}", Checkbox)
            target = feature in selected
            if checkbox.value != target:
                self._feature_sync_events.add(feature)
                checkbox.value = target

    def _input_message(self, field: str) -> CardOverride:
        """Parse one typed value and defer canonicalizing its draft until settings save succeeds."""
        text = self.query_one(f"#card-input-{field}", Input).value.strip()
        kind = next(kind for name, _label, kind in _EDITABLE_FIELDS if name == field)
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
        if field in {"prompt_jobs", "chat_jobs"}:
            value = (
                not bool(getattr(self._state.settings.card, field))
                if self._state and self._state.settings
                else _OVERRIDES[field][0]
            )
        elif field in {"vision", "prompt_overflow_refused"}:
            existing = getattr(self._state.settings.card, field) if self._state and self._state.settings else "auto"
            value = "auto" if existing != "auto" else _OVERRIDES[field][0]
        else:
            if self._is_overridden(field):
                value = _AUTO_VALUES[field]
            else:
                card_field = self._state.card.fields.get(field) if self._state and self._state.card else None
                value = card_field.value if card_field is not None else _OVERRIDES[field][0]
        return CardOverride(field, value)

    def _suggestion_message(self, index: int) -> CardOverride:
        """Build a message from the current suggestion list instead of stale widget text."""
        field = self._state.card.fields.get("models") if self._state and self._state.card else None
        suggestions = _suggestions(field.note) if field else []
        self._pending_commits.add("model_name")
        return CardOverride("model_name", suggestions[index] if index < len(suggestions) else None)

    def on_input_changed(self, event: Input.Changed) -> None:
        """Retain draft text and avoid overwriting it on an unrelated engine/card refresh."""
        field = (event.input.id or "").removeprefix("card-input-")
        if field in {name for name, _label, _kind in _EDITABLE_FIELDS} and not self._syncing_inputs:
            self._drafts[field] = event.value
            self._pending_commits.discard(field)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        field = (event.input.id or "").removeprefix("card-input-")
        if field in {name for name, _label, _kind in _EDITABLE_FIELDS}:
            self.post_message(self._input_message(field))

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        feature = (event.checkbox.id or "").removeprefix("card-feature-")
        if feature in self._feature_sync_events:
            self._feature_sync_events.discard(feature)
            return
        if feature not in {name for name, _label in _CHAT_FEATURES} or self._syncing_inputs:
            return
        enabled = [
            name
            for name, _label in _CHAT_FEATURES
            if (checkbox := self.query_one(f"#card-feature-{name}", Checkbox)).value and not checkbox.disabled
        ]
        self._pending_commits.add("chat_features")
        self.post_message(CardOverride("chat_features", enabled))

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        zone = event.hot_zone
        if zone.id == "card-refresh":
            from basalt_worker.tui.messages import Refresh

            self.post_message(Refresh("all"))
        elif zone.id == "card-reset":
            for field in _OVERRIDES:
                self.post_message(CardOverride(field, _AUTO_VALUES[field]))
