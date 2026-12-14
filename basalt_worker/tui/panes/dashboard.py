"""Dashboard pane — "is my worker working, and is it earning?" at a glance.

Everything shown is read from the handed-over :class:`~basalt_worker.tui.store.UiState`:
four clickable status cards (worker, engine, kudos, this worker's standing on the horde),
the start/stop gesture, the newest ten jobs as one-click rows into the Jobs pane, and the
active alerts with their dismiss buttons. The horde card is this worker's record, not the
horde's own load. Acting is by message only:
:class:`~basalt_worker.tui.messages.PaneOpen` for navigation,
:class:`~basalt_worker.tui.messages.WorkerStart` /
:class:`~basalt_worker.tui.messages.WorkerStop` (the shell confirms a stop),
:class:`~basalt_worker.tui.messages.JobSelect` followed by
:class:`~basalt_worker.tui.messages.PaneOpen` for a job row, and
:class:`~basalt_worker.tui.messages.AlertDismiss` for an alert.
"""

from __future__ import annotations

import re
from typing import ClassVar

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.markup import escape
from textual.widgets import Static

from basalt_worker.console import terminal_safe
from basalt_worker.i18n import state_label, tr
from basalt_worker.tui.job_table import LiteralRow, job_cells, job_header, job_state_label
from basalt_worker.tui.messages import AlertDismiss, JobSelect, PaneOpen, WorkerStart, WorkerStop
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import JobRow, UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill, StatusCard

__all__ = ["DashboardPane"]

#: Every value the state does not have is shown as this dash, never as None.
_MISSING = "—"

#: Worker states in which the start/stop zone stops the worker.
_STOP_STATES = frozenset({"online", "starting", "draining"})

#: Jobs shown in the recent-jobs section, newest first.
_MAX_JOB_ROWS = 10

#: Characters allowed in a Textual DOM id (see ``textual.dom.check_identifiers``).
_ID_SAFE = re.compile(r"[^A-Za-z0-9_-]")

#: Below this pane width the four cards stack 2×2; at or above it they sit in one row.
#: 80×24 leaves the pane about 56 columns (sidebar is 24); 200×60 leaves about 176.
_NARROW_BELOW = 120

#: Horde modes that stop this worker getting jobs: the flag name and its word's key.
_BLOCKING_MODES: tuple[tuple[str, str], ...] = (
    ("maintenance_mode", "activity.horde.mode.maintenance"),
    ("invite_only_mode", "activity.horde.mode.invite_only"),
    ("raid_mode", "activity.horde.mode.raid"),
)


def _sanitise(raw: str) -> str:
    """Turn arbitrary data text (a job id, an alert key) into a valid DOM id fragment.

    Every character outside ``[A-Za-z0-9_-]`` becomes ``-``; the caller's prefix
    (``job-``, ``alert-``, ``dismiss-``) guarantees the required non-digit first character.
    """
    return _ID_SAFE.sub("-", raw)


def _number(value: object) -> str:
    """A number from the state as text, or the dash when there is none.

    Booleans are not numbers here; floats get one decimal, as the kudos card does.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return _MISSING
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def _uptime_text(session: dict[str, object]) -> str:
    """The uptime line: ``uptime 1h 02m``, ``just started`` under a minute, the dash without one."""
    value = session.get("uptime_s")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return _MISSING
    seconds = max(0, int(value))
    if seconds < 60:
        return tr("activity.uptime.just_started")
    hours, minutes = divmod(seconds // 60, 60)
    if hours:
        return tr("activity.uptime.hours", hours=hours, minutes=f"{minutes:02d}")
    return tr("activity.uptime.minutes", minutes=minutes)


def _duration_cell(row: JobRow) -> str:
    """A job's duration cell: seconds once finished, ``running`` while it runs."""
    if row.state == "running":
        return job_state_label(row.state)
    return _MISSING if row.duration_s is None else f"{row.duration_s:.1f}s"


def _pill_level(alert_level: str) -> str:
    """Map an alert level onto one of :data:`Pill.LEVELS`."""
    return {"info": "info", "warning": "warn", "error": "error"}.get(alert_level, "neutral")


class DashboardPane(Pane):
    """The worker at a glance: status cards, start/stop, recent jobs, alerts."""

    NAME: ClassVar[str] = "dashboard"
    TITLE: ClassVar[str] = "Dashboard"

    DEFAULT_CSS = """
    .stat-card {
        width: 1fr;
        text-wrap: wrap;
        text-overflow: clip;
    }
    /* Horizontal's own default is height 1fr, which would swallow the pane. */
    #cards {
        height: auto;
    }
    /* An explicit height: a grid container ignores height: auto (Textual 8.2.8). */
    #cards.-narrow {
        layout: grid;
        grid-size: 2 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 1 1;
        height: auto;
    }
    #start-stop {
        width: auto;
    }
    #first-run {
        width: auto;
    }
    #uptime {
        width: 1fr;
    }
    #worker-reason {
        width: 1fr;
    }
    #jobs-list, #alerts-list {
        height: auto;
    }
    .job-row {
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    /* Same padding as ClickableRow, so the header's columns sit on the rows' columns. */
    #jobs-header {
        height: 1;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
        text-style: bold;
    }
    .alert-pill, .alert-dismiss {
        width: auto;
    }
    """

    def __init__(self, *, id=None) -> None:  # noqa: A002 - Textual's widget signature
        """Create the dashboard pane.

        Args:
            id: Optional DOM id.
        """
        super().__init__(id=id)
        self._state: UiState | None = None  # the last rendered state (the start/stop gesture reads it)
        self._jobs_signature: tuple | None = None  # change detector for the job rows
        self._alerts_signature: tuple | None = None  # change detector for the alert blocks
        self._job_by_row: dict[str, str] = {}  # DOM row id -> the row's real job id

    # --- composition ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title")
        with VerticalScroll(classes="grow", id="dash-scroll"):
            # Not a ``.row``: the theme's ``.row`` rule lives in the app stylesheet and would
            # beat this pane's grid (app CSS outranks DEFAULT_CSS). Horizontal is already a row.
            with Horizontal(id="cards"):
                yield StatusCard(
                    tr("activity.card.worker"),
                    "",
                    "",
                    classes="stat-card",
                    id="card-worker",
                    message=lambda: PaneOpen("worker"),
                )
                yield StatusCard(
                    tr("activity.card.engine"),
                    "",
                    "",
                    classes="stat-card",
                    id="card-engine",
                    message=lambda: PaneOpen("engine"),
                )
                yield StatusCard(
                    tr("activity.card.kudos"),
                    "",
                    "",
                    classes="stat-card",
                    id="card-kudos",
                    message=lambda: PaneOpen("horde"),
                )
                yield StatusCard(
                    tr("activity.card.horde"),
                    "",
                    "",
                    classes="stat-card",
                    id="card-horde",
                    message=lambda: PaneOpen("horde"),
                )
            with Horizontal(classes="row", id="actions"):
                yield HotZone(tr("activity.action.start"), id="start-stop")
                yield StatusCard(
                    tr("activity.firstrun.title"),
                    tr("activity.firstrun.value"),
                    tr("activity.firstrun.hint"),
                    id="first-run",
                    message=self._next_step_message,
                )
                yield Static(_MISSING, classes="muted", id="uptime")
                yield Static("", classes="muted", id="worker-reason")
            yield Static(tr("activity.section.recent_jobs"), classes="section-title", id="jobs-title")
            header = Static(
                job_header(),
                classes="muted",
                id="jobs-header",
            )
            header.display = False
            yield header
            yield Static(tr("activity.empty.jobs"), classes="muted", id="jobs-empty")
            with Vertical(id="jobs-list"):
                pass
            yield Static(tr("activity.section.alerts"), classes="section-title", id="alerts-title")
            yield Static(tr("activity.empty.alerts"), classes="muted", id="alerts-empty")
            with Vertical(id="alerts-list"):
                pass

    # --- layout ---------------------------------------------------------------------

    def on_mount(self) -> None:
        """Apply the card layout once the pane has a size (the first resize may already have passed)."""
        self.call_after_refresh(self._apply_card_layout)

    def on_resize(self, event: Resize) -> None:
        """Stack the cards when the pane is narrow. Read ``event.size``: ``self.size`` is still the old one."""
        self._set_card_layout(event.size.width)

    def _apply_card_layout(self) -> None:
        """The card layout from the size the pane has now (after the first refresh)."""
        self._set_card_layout(self.size.width)

    def _set_card_layout(self, width: int) -> None:
        """2×2 below :data:`_NARROW_BELOW` columns, one row at or above it."""
        if not width:
            return
        self.query_one("#cards").set_class(width < _NARROW_BELOW, "-narrow")

    # --- state ----------------------------------------------------------------------

    def render_state(self, state: UiState) -> None:
        """Bring every card, line and list up to date with ``state``; cheap and idempotent."""
        self._state = state
        self._set_card("card-worker", *self._worker_card(state))
        self._set_card("card-engine", *self._engine_card(state))
        self._set_card("card-kudos", *self._kudos_card(state))
        self._set_card("card-horde", *self._horde_card(state))
        self._render_actions(state)
        self._render_jobs(state)
        self._render_alerts(state)

    def _set_card(self, card_id: str, title: str, value: str, hint: str) -> None:
        """Write a status card's three lines (its reactives re-render it)."""
        card = self.query_one(f"#{card_id}", StatusCard)
        card.title = title
        card.value = value
        card.hint = hint

    def _worker_card(self, state: UiState) -> tuple[str, str, str]:
        """The worker card: the state, and the configured name with the served model."""
        name = _MISSING
        if state.settings is not None:
            name = state.settings.worker.name or _MISSING
        model = state.card.engine_model_id if state.card is not None else None
        return tr("activity.card.worker"), state_label(state.worker_state), f"{name} · {model or _MISSING}"

    def _engine_card(self, state: UiState) -> tuple[str, str, str]:
        """The engine card: the state (while loading, with the percent) and mode, model, context."""
        value = state_label(state.engine_state)
        if state.engine_state == "loading" and state.engine.load_percent is not None:
            value = tr("activity.engine.loading", percent=f"{state.engine.load_percent:g}")
        mode = tr("activity.engine.managed" if state.engine_managed else "activity.engine.attached")
        model = state.card.engine_model_id if state.card is not None else state.engine.model_id
        return tr("activity.card.engine"), value, f"{mode} · {model or _MISSING} · {_number(state.engine.n_ctx)}"

    def _kudos_card(self, state: UiState) -> tuple[str, str, str]:
        """The kudos card: the session total and its per-hour rate with the job counters."""
        session = state.session
        value = _number(session.get("kudos_total"))
        hint = tr(
            "activity.kudos.hint",
            per_job=_number(session.get("kudos_per_job")),
            per_hour=_number(session.get("kudos_per_hour")),
            jobs=_number(session.get("jobs_submitted")),
            faults=_number(session.get("jobs_faulted")),
        )
        return tr("activity.card.kudos"), value, hint

    def _horde_card(self, state: UiState) -> tuple[str, str, str]:
        """This worker's standing on the horde, not the horde's own load.

        The value is the kudos the horde has recorded for this worker (``kudos_rewards``
        on ``WorkerDetails``). The hint is a mode that stops this worker getting jobs,
        otherwise this worker's performance class and whether it is online.
        """
        record = state.worker_record if isinstance(state.worker_record, dict) else None
        value = (
            tr("activity.horde.not_listed")
            if record is None
            else tr("activity.horde.kudos", kudos=_number(record.get("kudos_rewards")))
        )
        return tr("activity.card.horde"), value, self._horde_hint(state, record)

    def _horde_hint(self, state: UiState, record: dict[str, object] | None) -> str:
        """Why this worker may not be getting jobs, or its standing when the horde is open."""
        if state.horde_stale:
            return tr("activity.horde.poll_failed")
        modes = state.modes if isinstance(state.modes, dict) else None
        if record is None and modes is None:
            return tr("activity.horde.no_answer")
        flags = modes or {}
        blocking = [tr(word) for key, word in _BLOCKING_MODES if flags.get(key) is True]
        if blocking:
            return " · ".join(blocking)
        if record is None:
            return tr("activity.horde.not_registered")
        performance = record.get("performance")
        online = record.get("online")
        if online is True:
            online_word: str | None = tr("activity.horde.online")
        elif online is False:
            online_word = tr("activity.horde.offline")
        else:
            online_word = None
        standing = [
            part
            for part in (performance if isinstance(performance, str) and performance else None, online_word)
            if part
        ]
        return " · ".join(standing) if standing else tr("activity.horde.listed")

    def _render_actions(self, state: UiState) -> None:
        """The start/stop gesture, the first-run card in its place, uptime and the worker reason."""
        self.notify_engine_loading(state)
        unconfigured = state.worker_state == "unconfigured"
        read_only = bool(getattr(self.app, "read_only", False))
        engine_down = state.engine_state == "down" and not state.engine_managed
        next_step = self.query_one("#first-run", StatusCard)
        needs_next_step = read_only or unconfigured or engine_down
        next_step.display = needs_next_step
        start_stop = self.query_one("#start-stop", HotZone)
        start_stop.display = not needs_next_step
        start_stop.disabled = read_only
        if read_only:
            next_step.title = tr("activity.next.readonly_title")
            next_step.value = tr("activity.next.readonly_value")
            next_step.hint = tr("activity.next.readonly_hint")
        elif unconfigured:
            next_step.title = tr("activity.next.key_title")
            next_step.value = tr("activity.next.key_value")
            next_step.hint = tr("activity.next.key_hint")
        elif engine_down:
            next_step.title = tr("activity.next.engine_title")
            next_step.value = tr("activity.next.engine_value")
            next_step.hint = tr("activity.next.engine_hint")
        if needs_next_step:
            self.query_one("#uptime", Static).display = False
        else:
            self.query_one("#uptime", Static).display = True
            start_stop.update(
                tr("activity.action.stop") if state.worker_state in _STOP_STATES else tr("activity.action.start")
            )
            self.query_one("#uptime", Static).update(_uptime_text(state.session))
        reason = self.query_one("#worker-reason", Static)
        text = state.worker_error if state.worker_state in ("error", "blocked", "unconfigured") else ""
        reason.display = bool(text)
        reason.update(escape(text))

    def _next_step_message(self) -> PaneOpen:
        """Open the one pane that addresses the current first unmet prerequisite."""
        state = self._state
        if bool(getattr(self.app, "read_only", False)):
            return PaneOpen("engine")
        if state is not None and state.worker_state == "unconfigured":
            return PaneOpen("settings")
        if state is not None and state.engine_state == "down":
            return PaneOpen("engine")
        return PaneOpen("settings")

    def _render_jobs(self, state: UiState) -> None:
        """The newest ten job rows, newest first; a muted line when there are none."""
        rows = list(reversed(state.jobs))[:_MAX_JOB_ROWS]
        signature = tuple(
            (row.job_id, row.state, row.kind, row.model, row.duration_s, row.reward, row.fault_reason) for row in rows
        )
        has_jobs = bool(rows)
        self.query_one("#jobs-title", Static).display = has_jobs
        self.query_one("#jobs-header", Static).display = has_jobs
        self.query_one("#jobs-empty", Static).display = not has_jobs
        self.query_one("#jobs-list", Vertical).display = has_jobs
        if signature == self._jobs_signature:
            return
        self._jobs_signature = signature
        self._job_by_row = {}
        rows_to_mount: list[ClickableRow] = []
        seen_ids: set[str] = set()
        for row in rows:
            fragment = _sanitise(row.job_id) or "unknown"
            row_id = f"job-{fragment}"
            suffix = 2
            while row_id in seen_ids:  # two ids sanitising alike must not share a DOM id
                row_id = f"job-{fragment}-{suffix}"
                suffix += 1
            seen_ids.add(row_id)
            rows_to_mount.append(LiteralRow(self._job_cells(row), id=row_id, classes="job-row"))
            self._job_by_row[row_id] = row.job_id
        self._rebuild_jobs(rows_to_mount)

    @work(exclusive=True, group="dashboard-jobs")
    async def _rebuild_jobs(self, rows_to_mount: list[ClickableRow]) -> None:
        """Swap the job rows: the removal is awaited, so re-mounted ids can never collide.

        A plain ``remove_children()`` + ``mount()`` pair is not safe from a synchronous
        ``render_state``: the pruning of the old rows completes *after* it returns, and
        re-mounting a row whose id is still held (any store change that keeps a row the
        pane already shows) raises ``DuplicateIds``. An exclusive worker that awaits the
        removal before mounting makes the swap atomic; a rebuild started while one is
        running replaces it (``exclusive``), and the newest one always completes.
        """
        listing = self.query_one("#jobs-list", Vertical)
        await listing.remove_children()
        if rows_to_mount:
            await listing.mount(*rows_to_mount)

    @staticmethod
    def _job_cells(row: JobRow) -> tuple[str, ...]:
        """One job row's cells, padded to the table's columns so they line up under the header.

        The model name and the fault reason are text from outside; they go through
        :func:`~basalt_worker.console.terminal_safe` before the columns are laid out, so
        the padding counts what will really be shown and the terminal obeys nothing hidden
        in them.
        """
        values = (
            job_state_label(row.state),
            row.kind or _MISSING,
            row.model or _MISSING,
            _duration_cell(row),
            _number(row.reward),
            row.fault_reason or _MISSING,
        )
        return job_cells(tuple(terminal_safe(value) for value in values))

    def _render_alerts(self, state: UiState) -> None:
        """Per alert (oldest first): a level pill, the title and body, and a dismiss zone."""
        signature = tuple((alert.key, alert.level, alert.title, alert.body) for alert in state.alerts)
        has_alerts = bool(state.alerts)
        self.query_one("#alerts-title", Static).display = has_alerts
        self.query_one("#alerts-empty", Static).display = not has_alerts
        self.query_one("#alerts-list", Vertical).display = has_alerts
        if signature == self._alerts_signature:
            return
        self._alerts_signature = signature
        mounted: list[Static] = []
        seen_ids: set[str] = set()
        for alert in state.alerts:
            fragment = _sanitise(alert.key)
            pill_id, text_id, dismiss_id = f"alert-{fragment}", f"alert-text-{fragment}", f"dismiss-{fragment}"
            suffix = 2
            while pill_id in seen_ids:  # two keys sanitising to one fragment: keep the ids unique
                pill_id = f"alert-{fragment}-{suffix}"
                text_id = f"alert-text-{fragment}-{suffix}"
                dismiss_id = f"dismiss-{fragment}-{suffix}"
                suffix += 1
            seen_ids.add(pill_id)
            # Pill.__init__ takes no classes (the widget is frozen); the class is what sizes the badge.
            level = _pill_level(alert.level)
            label = tr(f"activity.alert.{alert.level}") if level != "neutral" else alert.level
            pill = Pill(label, level, id=pill_id)
            pill.add_class("alert-pill")
            mounted.append(pill)
            mounted.append(Static(f"[b]{escape(alert.title)}[/]\n{escape(alert.body)}", id=text_id))
            mounted.append(
                HotZone(
                    tr("activity.action.dismiss"),
                    id=dismiss_id,
                    classes="alert-dismiss gap",
                    message=lambda key=alert.key: AlertDismiss(key),
                )
            )
        self._rebuild_alerts(mounted)

    @work(exclusive=True, group="dashboard-alerts")
    async def _rebuild_alerts(self, mounted: list[Static]) -> None:
        """Swap the alert widgets; the removal is awaited (see :meth:`_rebuild_jobs`)."""
        listing = self.query_one("#alerts-list", Vertical)
        await listing.remove_children()
        if mounted:
            await listing.mount(*mounted)

    # --- gestures ---------------------------------------------------------------------

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        """The gestures the pane itself resolves: start/stop, and a job row's two messages."""
        zone_id = event.hot_zone.id
        if zone_id == "start-stop":
            worker_state = self._state.worker_state if self._state is not None else ""
            if worker_state in _STOP_STATES:
                self.post_message(WorkerStop())
            else:
                self.post_message(WorkerStart())
            return
        if zone_id in self._job_by_row:
            job_id = self._job_by_row[zone_id]
            self.post_message(JobSelect(job_id))
            self.post_message(PaneOpen("jobs"))
