"""Jobs pane — which jobs the horde gave this worker, how each went, and what a job asked for.

The pane is a view over ``UiState.jobs`` (the store's ring of :class:`~basalt_worker.tui.store.JobRow`,
metadata only). Its two controls are the local filter (All → Running → Finished → Faulted) and the
privacy toggle, which posts :class:`~basalt_worker.tui.messages.PrivacyToggle` and lets the shell
flip the flag.

Privacy: what a job was given is read through exactly one door —
``await self.app.job_text(job_id)`` — and only while ``state.privacy_show_prompts`` is on. While
the toggle is off the pane fetches nothing at all: the fetch worker is started only from the
on-branch of :meth:`render_state`. The fetched text is written straight into the ``#job-text``
widget and is never logged, copied or cached by the pane.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any, ClassVar

from rich.cells import set_cell_size
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Static

from basalt_worker.console import terminal_safe
from basalt_worker.engine.jobs_types import Outcome
from basalt_worker.i18n import tr
from basalt_worker.tui.job_table import LiteralRow, job_state_label, state_width
from basalt_worker.tui.messages import JobSelect, PrivacyToggle
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import JobRow, UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone

__all__ = ["JobsPane"]

#: The filter cycle, in order; the pane starts at All.
_FILTERS: tuple[str, ...] = ("all", "running", "finished", "faulted")

#: The job states each filter keeps (Faulted also covers cancelled and abandoned).
_FAULTED_STATES = frozenset({"faulted", "cancelled", "abandoned"})

#: Characters a DOM id cannot hold (anything outside Textual's id alphabet).
_UNSAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9_-]")

#: The detail lines, in the order they are shown; each holds one fact of the selected job.
_DETAIL_IDS: tuple[str, ...] = (
    "detail-id",
    "detail-kind",
    "detail-model",
    "detail-state",
    "detail-age",
    "detail-duration",
    "detail-reward",
    "detail-fault",
    "detail-finish",
    "detail-usage",
    "detail-dropped",
    "detail-progress",
    "detail-prep",
)

#: What ``#job-text`` says when the runtime kept nothing for the selected job.
_NOTHING_KEPT_KEY = "activity.jobs.nothing_kept"


def _fmt_duration(row: JobRow) -> str:
    """The duration cell: ``running`` while the job runs, the seconds when known, ``—`` otherwise."""
    if row.state == "running":
        return job_state_label(row.state)
    if row.duration_s is None:
        return "—"
    return f"{row.duration_s:.1f}s"


def _fmt_reward(row: JobRow) -> str:
    """The reward cell: the kudos with one decimal, ``—`` when the job earned none."""
    if row.reward is None:
        return "—"
    return f"{row.reward:.1f}"


def _fmt_age(started_at: float) -> str:
    """The ``#detail-age`` fact: how long ago the job started, on the monotonic clock."""
    if started_at == 0.0:  # JobRow's unset value; demo history can predate the clock origin.
        return "—"
    seconds = max(0.0, time.monotonic() - started_at)
    if seconds < 60.0:
        return tr("activity.jobs.age_s", seconds=f"{seconds:.0f}")
    if seconds < 3600.0:
        return tr("activity.jobs.age_min", minutes=f"{seconds / 60:.0f}")
    return tr("activity.jobs.age_h", hours=f"{seconds / 3600:.1f}")


def _fmt_usage(usage: Mapping[str, Any] | None) -> str:
    """The ``#detail-usage`` fact: prompt and completion tokens, ``—`` for what is missing."""
    if not usage:
        return "—"
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if prompt is None and completion is None:
        return "—"
    parts = [
        tr("activity.jobs.usage_prompt", tokens=prompt if prompt is not None else "—"),
        tr("activity.jobs.usage_completion", tokens=completion if completion is not None else "—"),
    ]
    return " · ".join(parts)


def _fmt_finish(outcome: Outcome | None) -> str:
    """The ``#detail-finish`` fact: the finish reason, where either runner recorded it.

    The prompt runner keeps it in ``usage["finish_reason"]`` (its ``usage`` holds nothing
    else); the chat runner keeps it in ``submit_body["finish_reason"]``.
    """
    if outcome is None:
        return "—"
    if outcome.usage.get("finish_reason") is not None:
        return str(outcome.usage["finish_reason"])
    if outcome.submit_body is not None and outcome.submit_body.get("finish_reason") is not None:
        return str(outcome.submit_body["finish_reason"])
    return "—"


def _fmt_prep(prep: Mapping[str, Any] | None) -> str:
    """The ``#detail-prep`` fact: what the runners recorded while preparing the request.

    The prompt runner (``engine/job_prompt.py``) fills ``action`` (``engine`` | ``passthrough``),
    ``source`` (the detected adapter table's name or ``None``), ``thinking`` (``off`` | ``budget``
    | ``unrestricted``) and ``budget_from``. Empty ``prep`` shows ``—``.
    """
    if not prep:
        return "—"
    parts: list[str] = []
    action = prep.get("action")
    source = prep.get("source")
    if action and source:
        parts.append(tr("activity.jobs.prep_from", action=action, source=source))
    elif action:
        parts.append(str(action))
    elif source:
        parts.append(tr("activity.jobs.prep_source", source=source))
    thinking = prep.get("thinking")
    budget_from = prep.get("budget_from")
    if thinking and budget_from:
        parts.append(tr("activity.jobs.prep_thinking_budget", thinking=thinking, budget_from=budget_from))
    elif thinking:
        parts.append(tr("activity.jobs.prep_thinking", thinking=thinking))
    known = {"action", "source", "thinking", "budget_from"}
    for key in sorted(prep):
        if key not in known:
            parts.append(f"{key}={prep[key]}")
    return " · ".join(parts) if parts else "—"


class JobsPane(Pane):
    """The job history: the filter and privacy controls, the table, the detail, the prompt text."""

    NAME: ClassVar[str] = "jobs"
    TITLE: ClassVar[str] = "Jobs"

    DEFAULT_CSS = """
    /* The detail blocks start hidden: render_state shows exactly the ones the state calls for. */
    #job-detail-title, #detail-id, #detail-kind, #detail-model, #detail-state, #detail-age,
    #detail-duration, #detail-reward, #detail-fault, #detail-finish, #detail-usage,
    #detail-dropped, #detail-progress, #detail-prep, #job-text-title, #job-text {
        display: none;
    }
    #jobs-split {
        height: 1fr;
    }
    #jobs-scroll, #job-details {
        width: 1fr;
        height: 1fr;
    }
    #job-details {
        border-left: solid $primary;
        padding-left: 1;
    }
    #jobs-controls {
        width: 1fr;
    }
    #filter, #privacy {
        width: auto;
    }
    #job-count {
        width: 1fr;
        height: 3;
        padding: 0 1;
        content-align: center middle;
    }
    #jobs-header {
        height: 1;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    .job-row {
        height: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    .detail-line { height: auto; }
    #job-text-title {
        margin-top: 1;
    }
    #job-text {
        padding: 0 1;
        margin-bottom: 1;
    }
    #jobs-empty, #job-detail-empty {
        padding: 0 1;
    }
    """

    def __init__(self, *, id: str | None = None) -> None:  # noqa: A002 - Textual's widget signature
        """Create the jobs pane (its local control state starts at the defaults)."""
        super().__init__(id=id)
        self._state: UiState | None = None  # the last state render_state was called with
        self._filter: str = "all"  # the local filter; cycles through _FILTERS
        self._text_job: str | None = None  # the job the prompt section last fetched for
        self._rows: dict[str, ClickableRow] = {}  # one row widget per job in state.jobs
        self._id_bases: dict[str, int] = {}  # sanitised id base → how many jobs claimed it

    # --- composition ----------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title", markup=False)
        with Horizontal(classes="row", id="jobs-controls"):
            yield HotZone(self._filter_label(), id="filter")
            yield HotZone(tr("activity.jobs.prompt_off"), id="privacy", message=lambda: PrivacyToggle(None))
            yield Static(tr("activity.jobs.count", total=0, running=0), classes="muted", id="job-count", markup=False)
        with Horizontal(id="jobs-split"):
            with VerticalScroll(id="jobs-scroll"):
                yield Static(self._header_text(), classes="muted", id="jobs-header", markup=False)
                yield Static(tr("activity.empty.jobs"), classes="muted", id="jobs-empty", markup=False)
            with VerticalScroll(id="job-details"):
                yield Static(
                    tr("activity.jobs.detail_title"), classes="section-title", id="job-detail-title", markup=False
                )
                for line_id in _DETAIL_IDS:
                    yield Static("—", classes="detail-line muted", id=line_id, markup=False)
                yield Static(tr("activity.jobs.select_hint"), classes="muted", id="job-detail-empty", markup=False)
                yield Static(
                    tr("activity.jobs.prompt_title"), classes="section-title", id="job-text-title", markup=False
                )
                yield Static(tr("activity.jobs.select_job"), id="job-text", markup=False)

    # --- state ----------------------------------------------------------------------

    def render_state(self, state: UiState) -> None:
        """Bring the table, the counts, the detail and the prompt section up to date with ``state``."""
        self._state = state
        privacy = state.privacy_show_prompts
        self.query_one("#privacy", HotZone).update(
            tr("activity.jobs.prompt_on" if privacy else "activity.jobs.prompt_off")
        )
        self._render_rows(state)
        self._render_detail(state)
        self._render_prompt_section(state)

    # --- labels ---------------------------------------------------------------------

    def _filter_label(self) -> str:
        """The filter zone's label: the localized word for the active cycle step."""
        return tr("activity.jobs.filter", filter=tr(f"activity.filter.{self._filter}"))

    @staticmethod
    def _header_text() -> str:
        """The two-column header, padded to the rows' state column so header and rows align."""
        return f"{set_cell_size(tr('activity.jobs.column.state'), state_width())}  {tr('activity.jobs.column.job')}"

    # --- table ----------------------------------------------------------------------

    def _passes(self, row: JobRow) -> bool:
        """Whether ``row`` survives the current filter."""
        if self._filter == "running":
            return row.state == "running"
        if self._filter == "finished":
            return row.state == "submitted"
        if self._filter == "faulted":
            return row.state in _FAULTED_STATES
        return True

    def _render_rows(self, state: UiState) -> None:
        """Bring the table up to date: one persistent row per job, newest first, filtered by display.

        The rows are direct flow children of the pane's scroll container, always inserted right
        after the header (the header is child 0, so ``before=1`` is the top of the row block).
        Rows are created once per job id and updated in place (the ``cells`` and ``selected``
        reactives repaint only on a change), so a render never re-mounts a row that exists —
        which also keeps DOM ids unique across the renders the shell runs after every change.
        """
        scroller = self.query_one("#jobs-scroll", VerticalScroll)
        live = {row.job_id for row in state.jobs}
        gone = [widget for job_id, widget in self._rows.items() if job_id not in live]
        if gone:
            self._rows = {job_id: widget for job_id, widget in self._rows.items() if job_id in live}
            scroller.remove_children(gone)
        visible = [row for row in reversed(state.jobs) if self._passes(row)]
        visible_ids = {row.job_id for row in visible}
        new_rows: list[ClickableRow] = []
        for row in visible:
            widget = self._rows.get(row.job_id)
            if widget is None:
                widget = self._build_row(row)
                self._rows[row.job_id] = widget
                new_rows.append(widget)  # collected newest first, mounted in that order
                widget.cells = self._cells(row)
                widget.set_selected(row.job_id == state.selected_job)
                continue
            widget.cells = self._cells(row)
            widget.set_selected(row.job_id == state.selected_job)
        if new_rows:
            scroller.mount(*new_rows, before=1)  # the batch keeps its order at the top of the block
        for job_id, widget in self._rows.items():
            widget.display = job_id in visible_ids
        self.query_one("#jobs-empty", Static).display = not visible
        if not visible:
            self.query_one("#jobs-empty", Static).update(self._empty_text())
        running = sum(1 for row in visible if row.state == "running")
        self.query_one("#job-count", Static).update(tr("activity.jobs.count", total=len(visible), running=running))

    def _build_row(self, row: JobRow) -> ClickableRow:
        """One row widget for ``row``, its ``message`` closing over the real job id.

        The row is a :class:`~basalt_worker.tui.job_table.LiteralRow`: its cells carry
        text from the horde, and they render as they are — no markup in them for a
        parser to swallow.
        """
        return LiteralRow(
            self._cells(row),
            id=self._dom_id(row.job_id),
            classes="job-row",
            message=lambda job_id=row.job_id: JobSelect(job_id),
        )

    @staticmethod
    def _cells(row: JobRow) -> tuple[str, ...]:
        """Keep the state and identity visible beside the full detail pane.

        The cells carry text that came from outside (a horde request's job id and model
        name), so they go through :func:`~basalt_worker.console.terminal_safe`: the
        terminal must not obey control characters hidden in them.
        """
        cells = (row.job_id, row.kind or "—", row.model or "—", row.fault_reason or "")
        return (set_cell_size(job_state_label(row.state), state_width()),) + tuple(
            terminal_safe(cell) for cell in cells
        )

    def _dom_id(self, job_id: str) -> str:
        """A DOM id for ``job_id``: every character outside Textual's id alphabet becomes ``_``, a
        leading digit gets a ``j`` prefix, and a collision (two ids sanitising alike) is broken by
        a counter suffix. Called once per job; the real id stays in the row's ``message`` factory."""
        base = _UNSAFE_ID_CHARS.sub("_", job_id)
        if not base or base[0].isdigit():
            base = f"j{base}"
        claimed = self._id_bases.get(base, 0)
        self._id_bases[base] = claimed + 1
        return f"job-{base}" if claimed == 0 else f"job-{base}-{claimed}"

    def _empty_text(self) -> str:
        """What ``#jobs-empty`` says: nothing ever, or nothing under the chosen filter."""
        if self._filter == "all":
            return tr("activity.empty.jobs")
        return tr("activity.jobs.empty_filtered", filter=tr(f"activity.filter.{self._filter}"))

    # --- detail ---------------------------------------------------------------------

    def _selected_row(self, state: UiState) -> JobRow | None:
        """The selected job's row, or ``None`` without a selection (or after the ring dropped it)."""
        if state.selected_job is None:
            return None
        for row in reversed(state.jobs):
            if row.job_id == state.selected_job:
                return row
        return None

    def _render_detail(self, state: UiState) -> None:
        """Fill the thirteen detail lines, or hide the block when nothing is selected."""
        row = self._selected_row(state)
        has_selection = row is not None
        self.query_one("#job-detail-title", Static).display = has_selection
        for line_id in _DETAIL_IDS:
            self.query_one(f"#{line_id}", Static).display = has_selection
        self.query_one("#job-detail-empty", Static).display = not has_selection
        if row is None:
            return
        outcome = row.outcome
        if outcome is not None and outcome.dropped:
            dropped = ", ".join(outcome.dropped)
        else:
            dropped = tr("activity.jobs.dropped_none") if outcome is not None else "—"
        progress = str(outcome.progress_posts) if outcome is not None else "—"
        prep = _fmt_prep(outcome.prep) if outcome is not None else "—"
        facts: dict[str, str] = {
            "detail-id": tr("activity.jobs.fact_id", value=row.job_id),
            "detail-kind": tr("activity.jobs.fact_kind", value=row.kind or "—"),
            "detail-model": tr("activity.jobs.fact_model", value=row.model or "—"),
            "detail-state": tr("activity.jobs.fact_state", value=job_state_label(row.state)),
            "detail-age": _fmt_age(row.started_at),
            "detail-duration": tr("activity.jobs.fact_duration", value=_fmt_duration(row)),
            "detail-reward": tr("activity.jobs.fact_reward", value=_fmt_reward(row)),
            "detail-fault": tr("activity.jobs.fact_fault", value=row.fault_reason or "—"),
            "detail-finish": tr("activity.jobs.fact_finish", value=_fmt_finish(outcome)),
            "detail-usage": tr(
                "activity.jobs.fact_usage", value=_fmt_usage(outcome.usage if outcome is not None else None)
            ),
            "detail-dropped": tr("activity.jobs.fact_dropped", value=dropped),
            "detail-progress": tr("activity.jobs.fact_progress", value=progress),
            "detail-prep": tr("activity.jobs.fact_prep", value=prep),
        }
        for line_id, line in facts.items():
            self.query_one(f"#{line_id}", Static).update(terminal_safe(line))
        self.query_one("#job-detail-title", Static).update(
            terminal_safe(tr("activity.jobs.detail_of", job_id=row.job_id))
        )

    # --- prompt text ------------------------------------------------------------------

    def _render_prompt_section(self, state: UiState) -> None:
        """Show the prompt section only while prompts are shown; fetch through the one door."""
        privacy = state.privacy_show_prompts
        selected_row = self._selected_row(state)
        has_prompt_context = state.selected_job is None or selected_row is not None
        self.query_one("#job-text-title", Static).display = privacy and has_prompt_context
        text_widget = self.query_one("#job-text", Static)
        text_widget.display = privacy and has_prompt_context
        if not privacy:
            # Hidden: forget the shown text and which job it belonged to. A later reveal
            # refetches through the door; nothing stale sits in the widget meanwhile.
            text_widget.update("")
            self._text_job = None
            return
        if state.selected_job is not None and selected_row is None:
            # A selected id can outlive the store's bounded job ring. Its prompt is no
            # longer an eligible selection, even if the runtime still has its payload.
            text_widget.update("")
            self._text_job = None
            return
        if state.selected_job is None:
            text_widget.update(tr("activity.jobs.select_job"))
            self._text_job = None
            return
        if self._text_job != state.selected_job:
            self._text_job = state.selected_job
            self._fetch_job_text(state.selected_job)

    @work(group="job-text", exclusive=True)
    async def _fetch_job_text(self, job_id: str) -> None:
        """Fetch one job's text through ``app.job_text`` and write it into ``#job-text``.

        The write lands only if the selection is still this job and prompts are still shown;
        anything else lets the text fall to the floor — the pane keeps no copy of it.
        """
        payload = await self.app.job_text(job_id)
        state = self._state
        if (
            state is None
            or state.selected_job != job_id
            or not state.privacy_show_prompts
            or self._selected_row(state) is None
        ):
            return
        self.query_one("#job-text", Static).update(self._payload_text(payload))

    @staticmethod
    def _payload_text(payload: Mapping[str, Any] | None) -> str:
        """The text to show: a prompt job's prompt, or a chat job's ``role: content`` paragraphs.

        The result goes through :func:`~basalt_worker.console.terminal_safe` even though
        the runtime already tidied what it kept: whatever the payload carries, the text
        written into ``#job-text`` holds no character the terminal would obey.
        """
        if not payload:
            return tr(_NOTHING_KEPT_KEY)
        kind = payload.get("kind")
        if kind == "prompt":
            return terminal_safe(str(payload.get("prompt") or "—"))
        if kind == "chat":
            messages = payload.get("messages")
            if isinstance(messages, list):
                paragraphs = [
                    f"{message.get('role')}: {message.get('content')}"
                    for message in messages
                    if isinstance(message, Mapping)
                ]
                if paragraphs:
                    return terminal_safe("\n\n".join(paragraphs))
        return "—"

    # --- controls ---------------------------------------------------------------------

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        """Cycle the local filter (the privacy zone posts its message through its factory)."""
        if event.hot_zone.id != "filter":
            return
        index = _FILTERS.index(self._filter)
        self._filter = _FILTERS[(index + 1) % len(_FILTERS)]
        event.hot_zone.update(self._filter_label())
        if self._state is not None:
            self._render_rows(self._state)
