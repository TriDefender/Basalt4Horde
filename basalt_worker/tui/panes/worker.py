"""Worker pane — the worker's status, its record on the horde, and its management.

The pane is a view over ``UiState``: the state pill and reason line, the facts
(the configured name, the advertised models and threads, the session uptime),
the horde's record of this worker, the moderator messages, and the controls
(start, stop, maintenance on/off, edit info, delete). It acts only by posting
messages; the shell confirms every destructive gesture (stop, maintenance on,
delete) and never this pane.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.markup import escape
from textual.widgets import Input, Static

from basalt_worker.console import terminal_safe
from basalt_worker.constants import BRIDGE_AGENT
from basalt_worker.i18n import state_label, tr
from basalt_worker.tui.job_table import LiteralRow
from basalt_worker.tui.levels import worker_pill_level
from basalt_worker.tui.messages import (
    WorkerDelete,
    WorkerInfoSave,
    WorkerMaintenance,
    WorkerStart,
    WorkerStop,
)
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill

__all__ = ["WorkerPane"]

#: Sentence keys for the two long sentences shown by ``compose`` (looked up at
#: render time — never translated at import).
_RECORD_EMPTY_KEY = "worker.record.empty"
_REMOVE_TEXT_KEY = "worker.remove.text"

#: The record lines: ``(widget id, the field's name in the horde's Worker schema,
#: the suffix of its ``worker.label.*`` key)``.
#: Field names come from ``docs/horde-swagger.json`` (``WorkerDetails`` / ``WorkerDetailsLite``).
_RECORD_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("record-id", "id", "id"),
    ("record-online", "online", "online"),
    ("record-trusted", "trusted", "trusted"),
    ("record-flagged", "flagged", "flagged"),
    ("record-suspicious", "suspicious", "suspicion"),
    ("record-uncompleted", "uncompleted_jobs", "uncompleted_jobs"),
    ("record-nonconformant", "nonconformant_replies", "nonconformant"),
    ("record-maintenance", "maintenance_mode", "maintenance"),
    ("record-paused", "paused", "paused"),
    ("record-team", "team", "team"),
    ("record-agent", "bridge_agent", "agent"),
    ("record-contact", "contact", "contact"),
    ("record-ipaddr", "ipaddr", "ip"),
)

#: The edit-info inputs: ``(input id, the field's name in the horde's Worker schema)``.
_INFO_FIELDS: tuple[tuple[str, str], ...] = (("#info", "info"), ("#name", "name"), ("#team", "team"))
_WORKER_ROW_PREFIX = "worker-row-"


def _record_value(value: Any) -> str:
    """One record value as text: booleans as yes/no, absent or empty values as a dash.

    The value is the horde's text (a worker's name, team or info); the terminal must
    not obey control characters hidden in it, so it goes through ``terminal_safe``.
    """
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return tr("worker.value.yes") if value else tr("worker.value.no")
    return terminal_safe(str(value))


def _team_name(value: Any) -> Any:
    """A record's ``team`` as the fact a line or an input can hold: its name (the schema
    sends a small object with ``id`` and ``name``; a plain string is taken as it is)."""
    if isinstance(value, dict):
        return value.get("name") or value.get("id") or None
    return value


#: Record fields whose raw value is not shown as it comes. ``suspicious`` is a count in the
#: horde's schema (zero is not suspicious); ``team`` is an object.
_RECORD_FORMATTERS: dict[str, Callable[[Any], str]] = {
    "suspicious": lambda value: "—" if value is None else (tr("worker.value.no") if value == 0 else str(value)),
    "team": lambda value: _record_value(_team_name(value)),
}


def _format_uptime(seconds: float) -> str:
    """An uptime in seconds as text; the first minute is not yet an uptime."""
    total = int(seconds)
    if total < 60:
        return tr("worker.uptime.just_started")
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return tr("worker.uptime.days", days=days, hours=hours)
    if hours:
        return tr("worker.uptime.hours", hours=hours, minutes=f"{minutes:02d}")
    return tr("worker.uptime.minutes", minutes=minutes)


class WorkerPane(Pane):
    """The worker's status and its management: up, down, and its info on the horde."""

    NAME: ClassVar[str] = "worker"
    TITLE: ClassVar[str] = "Worker"

    DEFAULT_CSS = """
    #state {
        width: auto;
    }
    #fact-name, #fact-model, #fact-threads, #fact-uptime, #fact-agent {
        height: 1;
        text-overflow: ellipsis;
    }
    #state-reason {
        width: 1fr;
        height: auto;
    }
    #record-fields {
        height: auto;
    }
    .record-line {
        height: 1;
        text-overflow: ellipsis;
    }
    #start, #stop, #maintenance-on, #maintenance-off {
        width: auto;
        margin-right: 1;
    }
    #maintenance-message {
        width: 1fr;
    }
    .field-label {
        width: auto;
    }
    #info, #name, #team {
        width: 1fr;
    }
    #save-info, #delete {
        width: auto;
    }
    #messages-list {
        height: auto;
    }
    """

    def __init__(self, *, id: str | None = None) -> None:  # noqa: A002 - Textual's widget signature
        """Create the worker pane.

        Args:
            id: Optional DOM id.
        """
        super().__init__(id=id)
        # Local control state only: the inputs are prefilled once (the first record seen)
        # and are never overwritten afterwards while the user types.
        self._state: UiState | None = None
        self._record_seen = False
        self._message_slots: list[Static] = []
        self._selected_worker_id: str | None = None
        self._workers_signature: tuple[tuple[str, tuple[str, ...]], ...] | None = None

    # --- composition ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title", markup=False)
        with VerticalScroll(classes="grow", id="worker-scroll"):
            with Horizontal(classes="row", id="state-row"):
                yield Pill("", "muted", id="state")
                yield Static("", classes="muted", id="state-reason", markup=False)
            stale = Static(tr("worker.stale"), id="worker-stale", classes="muted", markup=False)
            stale.display = False
            yield stale
            yield Static("", id="fact-name", markup=False)
            yield Static("", id="fact-model", markup=False)
            yield Static("", id="fact-threads", markup=False)
            yield Static("", id="fact-uptime", markup=False)
            yield Static("", id="fact-agent", markup=False)
            # The controls come before the horde's record: at the 80x24 minimum this keeps
            # Start, Stop and the maintenance zones on the first screen.
            yield Static(tr("worker.controls.title"), classes="section-title", id="controls-title", markup=False)
            with Horizontal(classes="row", id="controls-row"):
                yield HotZone(tr("worker.controls.start"), id="start", message=WorkerStart)
                yield HotZone(tr("worker.controls.stop"), id="stop", message=WorkerStop)
            with Horizontal(classes="row", id="maintenance-row"):
                yield HotZone(
                    tr("worker.controls.maintenance_on"), id="maintenance-on", message=self._maintenance_on_message
                )
                yield HotZone(
                    tr("worker.controls.maintenance_off"),
                    id="maintenance-off",
                    message=lambda: WorkerMaintenance(on=False),
                )
            yield Input(
                placeholder=tr("worker.controls.maintenance_placeholder"),
                id="maintenance-message",
            )
            yield Static(tr("worker.record.title"), classes="section-title", id="record-title", markup=False)
            yield Static(tr(_RECORD_EMPTY_KEY), id="record-empty", classes="muted", markup=False)
            with Vertical(id="record-fields"):
                for widget_id, _key, _label_key in _RECORD_FIELDS:
                    yield Static("", id=widget_id, classes="record-line", markup=False)
            yield Static(tr("worker.info.title"), classes="section-title", id="info-title", markup=False)
            with Horizontal(classes="row", id="info-row"):
                yield Static(tr("worker.label.info"), classes="muted field-label", id="info-label", markup=False)
                yield Input(id="info")
            with Horizontal(classes="row", id="name-row"):
                yield Static(tr("worker.info.rename"), classes="muted field-label", id="name-label", markup=False)
                yield Input(max_length=100, id="name")  # the horde allows 5..100 characters
            with Horizontal(classes="row", id="team-row"):
                yield Static(tr("worker.label.team"), classes="muted field-label", id="team-label", markup=False)
                yield Input(id="team")
            yield HotZone(tr("worker.controls.save"), id="save-info", message=self._save_info_message)
            yield Static(tr("worker.messages.title"), classes="section-title", id="messages-title", markup=False)
            yield Static(tr("worker.messages.empty"), id="messages-empty", classes="muted", markup=False)
            with Vertical(id="messages-list"):
                pass
            yield Static(tr("worker.remove.title"), classes="section-title", id="remove-title", markup=False)
            yield Static(tr(_REMOVE_TEXT_KEY), id="remove-text", markup=False)
            yield HotZone(tr("worker.remove.delete"), id="delete", message=self._delete_message)
            yield Static(tr("worker.workers.title"), classes="section-title", id="all-workers-title", markup=False)
            yield Static(
                tr("worker.workers.note"),
                id="all-workers-note",
                classes="muted",
                markup=False,
            )
            yield Static(
                tr("worker.workers.empty"),
                id="all-workers-empty",
                classes="muted",
                markup=False,
            )
            with Vertical(id="all-workers-list"):
                pass
            selected = Static("", id="all-worker-detail", markup=False)
            selected.display = False
            yield selected

    # --- message factories (one gesture posts one message) --------------------------

    def _maintenance_on_message(self) -> WorkerMaintenance:
        """The maintenance-on message: the typed message, or an empty one."""
        message = self.query_one("#maintenance-message", Input).value
        return WorkerMaintenance(on=True, message=message)

    def _save_info_message(self) -> WorkerInfoSave:
        """The info-save message: every unchanged (or empty-and-absent) field goes as ``None``."""
        info, name, team = self._info_args()
        return WorkerInfoSave(info=info, name=name, team=team)

    def _delete_message(self) -> WorkerDelete:
        """The delete message: the configured worker name; the shell asks for it typed."""
        return WorkerDelete(confirm_name=self._worker_name())

    # --- rendering ------------------------------------------------------------------

    def render_state(self, state: UiState) -> None:
        """Bring every line up to date with ``state``; cheap and idempotent."""
        self.notify_engine_loading(state)
        self._state = state
        worker_state = state.worker_state
        self.query_one("#state", Pill).set(state_label(worker_state), worker_pill_level(worker_state))
        self.query_one("#state-reason", Static).update(terminal_safe(self._reason_text(state)))
        self.query_one("#worker-stale", Static).display = state.horde_stale
        self._set_fact("#fact-name", tr("worker.label.name"), self._worker_name() or "—")
        self._set_fact("#fact-model", tr("worker.label.models"), self._models_text(state.card))
        self._set_fact("#fact-threads", tr("worker.label.threads"), self._threads_text(state.card))
        self._set_fact("#fact-uptime", tr("worker.label.uptime"), self._uptime_text(state.session))
        self.query_one("#fact-agent", Static).update(terminal_safe(tr("worker.fact.agent", agent=BRIDGE_AGENT)))
        self._render_record(state.worker_record)
        self._prefill_from_record(state.worker_record)
        self._update_controls(state)
        self.query_one("#delete", HotZone).update(
            escape(tr("worker.remove.delete_named", name=terminal_safe(self._worker_name())))
        )
        self._render_messages(state.messages)
        self._render_workers(state)

    def _workers(self, state: UiState) -> list[dict[str, Any]]:
        """Return well-formed worker rows from the key-scoped Horde worker snapshot."""
        return [worker for worker in state.workers if isinstance(worker, dict)]

    def _worker_id(self, worker: dict[str, Any]) -> str:
        """Return a stable local row id, preferring the Horde id and falling back to its name."""
        value = str(worker.get("id") or worker.get("name") or "unknown")
        safe_value = "".join(char if char.isalnum() or char in "-_" else "-" for char in value)
        return _WORKER_ROW_PREFIX + safe_value

    def _worker_cells(self, worker: dict[str, Any]) -> tuple[str, ...]:
        """Summarize one key-owned worker without exposing horde-wide figures.

        The name and the model list are the horde's text; they go through
        :func:`~basalt_worker.console.terminal_safe`.
        """
        online = worker.get("online")
        status = (
            tr("worker.value.online")
            if online is True
            else tr("worker.value.offline")
            if online is False
            else tr("worker.value.unknown")
        )
        models = worker.get("models")
        model_names = terminal_safe(", ".join(str(item) for item in models)) if isinstance(models, list) else "—"
        return (terminal_safe(str(worker.get("name") or "—")), status, model_names, str(worker.get("threads") or "—"))

    def _render_workers(self, state: UiState) -> None:
        """Render the account's workers as an inspection list, never an action target."""
        workers = self._workers(state)
        ids = [self._worker_id(worker) for worker in workers]
        if self._selected_worker_id not in ids:
            active_record = state.worker_record
            active_id = (
                str(active_record.get("id")) if isinstance(active_record, dict) and active_record.get("id") else ""
            )
            active_name = self._worker_name()
            self._selected_worker_id = next(
                (
                    row_id
                    for worker, row_id in zip(workers, ids, strict=True)
                    if (active_id and str(worker.get("id")) == active_id)
                    or (not active_id and worker.get("name") == active_name)
                ),
                ids[0] if ids else None,
            )
        rows_signature = tuple(
            (row_id, self._worker_cells(worker)) for worker, row_id in zip(workers, ids, strict=True)
        )
        self.query_one("#all-workers-empty", Static).display = not workers
        self.query_one("#all-workers-note", Static).display = bool(workers)
        if rows_signature != self._workers_signature:
            self._workers_signature = rows_signature
            rows = [
                LiteralRow(self._worker_cells(worker), id=row_id) for worker, row_id in zip(workers, ids, strict=True)
            ]
            for row in rows:
                row.set_selected(row.id == self._selected_worker_id)
            self._rebuild_worker_rows(rows)
        else:
            for row in self.query_one("#all-workers-list", Vertical).children:
                row.set_selected(row.id == self._selected_worker_id)
        selected = next(
            (worker for worker, row_id in zip(workers, ids, strict=True) if row_id == self._selected_worker_id),
            None,
        )
        detail = self.query_one("#all-worker-detail", Static)
        detail.display = selected is not None
        if selected is not None:
            detail.update(self._worker_detail(selected))

    def _worker_detail(self, worker: dict[str, Any]) -> str:
        """Show inspectable fields for the selected record, clearly labeled by its name."""
        label = str(worker.get("name") or worker.get("id") or "worker")
        return terminal_safe(
            f"{tr('worker.workers.detail_title', name=label)}\n"
            f"{tr('worker.label.id')}  {_record_value(worker.get('id'))}\n"
            f"{tr('worker.label.online')}  {_record_value(worker.get('online'))}\n"
            f"{tr('worker.label.maintenance')}  {_record_value(worker.get('maintenance_mode'))}\n"
            f"{tr('worker.label.trusted')}  {_record_value(worker.get('trusted'))}\n"
            f"{tr('worker.label.team')}  {_RECORD_FORMATTERS['team'](worker.get('team'))}\n"
            f"{tr('worker.label.info')}  {_record_value(worker.get('info'))}"
        )

    @work(exclusive=True, group="worker-table")
    async def _rebuild_worker_rows(self, rows: list[ClickableRow]) -> None:
        """Replace the key-owned worker rows without colliding with rows being unmounted."""
        listing = self.query_one("#all-workers-list", Vertical)
        await listing.remove_children()
        if rows:
            await listing.mount(*rows)

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        """Select a table row for inspection only; all controls remain bound to this session."""
        row_id = event.hot_zone.id or ""
        if not row_id.startswith(_WORKER_ROW_PREFIX) or self._state is None:
            return
        self._selected_worker_id = row_id
        self._render_workers(self._state)

    def _set_fact(self, widget_id: str, label: str, value: str) -> None:
        """One fact line: the label, two spaces, the value.

        The value can be text from the engine or the horde (the model list); it goes
        through :func:`~basalt_worker.console.terminal_safe`, and the line's widget
        renders literally, so nothing in it is parsed away.
        """
        self.query_one(widget_id, Static).update(terminal_safe(f"{label}  {value}"))

    def _reason_text(self, state: UiState) -> str:
        """Why the worker is in its state, or its pop line while online, or nothing."""
        if state.worker_error and state.worker_state in ("error", "blocked", "unconfigured"):
            return state.worker_error
        if state.worker_state == "online":
            return tr("worker.state.requesting", name=self._worker_name() or "—")
        if state.worker_state == "maintenance":
            return tr("worker.state.maintenance_hint")
        return ""

    def _worker_name(self) -> str:
        """The configured worker name, or an empty string before the first settings."""
        settings = self._state.settings if self._state is not None else None
        if settings is None:
            return ""
        return settings.worker.name

    @staticmethod
    def _models_text(card: Any) -> str:
        """The advertised models, comma-joined; a dash without a card or without models."""
        if card is None:
            return "—"
        field = card.fields.get("models")
        value = field.value if field is not None else None
        if not value:
            return "—"
        return ", ".join(str(item) for item in value)

    @staticmethod
    def _threads_text(card: Any) -> str:
        """The advertised thread count; a dash without a card or without the field."""
        if card is None:
            return "—"
        value = card.get("threads")
        if value is None or isinstance(value, bool):
            return "—"
        return str(value)

    @staticmethod
    def _uptime_text(session: dict[str, Any]) -> str:
        """The session's uptime, formatted; a dash when the snapshot has none."""
        value = session.get("uptime_s")
        if value is None or isinstance(value, bool) or not isinstance(value, int | float):
            return "—"
        return _format_uptime(float(value))

    def _render_record(self, record: dict[str, Any] | None) -> None:
        """The horde's record of this worker, one line per field; the empty sentence without one."""
        has_record = record is not None
        self.query_one("#record-title", Static).display = has_record
        self.query_one("#record-empty", Static).display = not has_record
        self.query_one("#record-fields", Vertical).display = has_record
        if record is None:
            return
        for widget_id, key, label_key in _RECORD_FIELDS:
            value = record.get(key)
            shown = _RECORD_FORMATTERS[key](value) if key in _RECORD_FORMATTERS else _record_value(value)
            self.query_one(f"#{widget_id}", Static).update(terminal_safe(f"{tr(f'worker.label.{label_key}')}  {shown}"))

    def _prefill_from_record(self, record: dict[str, Any] | None) -> None:
        """Fill the edit-info inputs once, the first time a record is seen — never again."""
        if self._record_seen or record is None:
            return
        self._record_seen = True
        for selector, key in _INFO_FIELDS:
            value = record.get(key)
            value = _team_name(value) if key == "team" else value
            if isinstance(value, str) and value:
                self.query_one(selector, Input).value = value

    def _update_controls(self, state: UiState) -> None:
        """Enable and disable the zones by the worker's state."""
        worker_state = state.worker_state
        unconfigured = worker_state == "unconfigured"
        read_only = bool(getattr(self.app, "read_only", False))
        self.query_one("#start", HotZone).disabled = read_only or worker_state in (
            "online",
            "starting",
            "draining",
            "unconfigured",
        )
        self.query_one("#stop", HotZone).disabled = (
            worker_state
            in (
                "stopped",
                "unconfigured",
                "maintenance",
                "error",
                "blocked",
            )
            or read_only
        )
        self.query_one("#maintenance-on", HotZone).disabled = read_only or worker_state in (
            "unconfigured",
            "maintenance",
        )
        self.query_one("#maintenance-off", HotZone).disabled = read_only or worker_state != "maintenance"
        self.query_one("#maintenance-message", Input).disabled = read_only or unconfigured
        self.query_one("#delete", HotZone).disabled = read_only or unconfigured
        self.query_one("#save-info", HotZone).disabled = read_only
        self._update_save_disabled(state)

    def _update_save_disabled(self, state: UiState) -> None:
        """The save zone sleeps while unconfigured and while nothing would change."""
        zone = self.query_one("#save-info", HotZone)
        if state.worker_state == "unconfigured" or bool(getattr(self.app, "read_only", False)):
            zone.disabled = True
            return
        zone.disabled = all(value is None for value in self._info_args())

    def _info_args(self) -> tuple[str | None, str | None, str | None]:
        """The ``(info, name, team)`` to save: ``None`` where the input matches the record."""
        record = self._state.worker_record if self._state is not None else None
        return tuple(self._changed_value(selector, record, key) for selector, key in _INFO_FIELDS)  # type: ignore[return-value]

    def _changed_value(self, selector: str, record: dict[str, Any] | None, key: str) -> str | None:
        """One input's value as a save argument: ``None`` when it would change nothing."""
        value = self.query_one(selector, Input).value
        if not value:
            return None  # an empty input leaves the field alone: nothing is ever cleared by accident
        current = record.get(key) if isinstance(record, dict) else None
        current = _team_name(current) if key == "team" else current
        return None if value == current else value

    def _render_messages(self, entries: list[dict[str, Any]]) -> None:
        """One line pair per moderator message; the empty sentence and no title without any.

        The entry widgets are pooled: mounted once, reused, and hidden when the list
        shrinks — ``render_state`` stays synchronous and never churns the DOM.
        """
        has_messages = bool(entries)
        self.query_one("#messages-title", Static).display = has_messages
        self.query_one("#messages-empty", Static).display = not has_messages
        container = self.query_one("#messages-list", Vertical)
        container.display = has_messages
        if len(self._message_slots) < len(entries) and container.is_attached:
            new_slots = [
                Static("", id=f"message-{index + 1}", classes="message-entry", markup=False)
                for index in range(len(self._message_slots), len(entries))
            ]
            self._message_slots.extend(new_slots)
            container.mount(*new_slots)
        for index, slot in enumerate(self._message_slots):
            if index < len(entries):
                slot.display = True
                slot.update(self._message_text(entries[index]))
            else:
                slot.display = False

    @staticmethod
    def _message_text(entry: dict[str, Any]) -> str:
        """One message's two lines: the text, then who sent it and to which worker.

        The message is the moderators' text; it goes through ``terminal_safe``, and the
        slot renders literally, so nothing in it is parsed away or obeyed by a terminal.
        """
        message = entry.get("message")
        text = message if isinstance(message, str) and message else "—"
        # The entry's shape is the horde's (``ResponseModelMessage``): who sent it, to which worker.
        origin = entry.get("origin")
        worker_id = entry.get("worker_id")
        second = " · ".join(str(part) for part in (origin, worker_id) if part) or "—"
        return terminal_safe(f"{text}\n{second}")

    # --- input events -----------------------------------------------------------------

    def on_input_changed(self, event: Input.Changed) -> None:
        """Typing in an edit-info input moves the save zone's disabled state."""
        if event.input.id in ("info", "name", "team") and self._state is not None:
            self._update_save_disabled(self._state)
