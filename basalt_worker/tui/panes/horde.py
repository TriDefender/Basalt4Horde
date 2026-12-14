"""Horde pane — the kudos monitor for this worker, not a horde-admin board.

What this worker earned, the owner account, the workers on this key, why pops were
skipped, and whether the horde is in a mode that stops this worker getting jobs.
Horde-wide load (queue size, worker counts, tokens per minute) is not shown.

Everything shown is read from the handed-over :class:`~basalt_worker.tui.store.UiState`.
Field names follow ``docs/horde-swagger.json`` (``UserDetails``, ``WorkerDetails``,
``HordeModes``, ``Newspiece``, and the ``skipped`` object of a text pop,
``NoValidRequestFound`` plus its Kobold extension) — the schema name, never an alias.
Acting is one message — :class:`~basalt_worker.tui.messages.Refresh` for the ``horde``
section; a worker row's click is local selection state and posts nothing.

Display text is looked up through :func:`basalt_worker.i18n.tr` at compose and render
time (never at import), keyed ``community.horde.*`` in ``basalt_worker/i18n/community.py``;
the pane title comes from the ``nav.*`` table. Schema words, user data and the skip
reasons' names stay literal.
"""

from __future__ import annotations

import re
import time
from typing import Any, ClassVar

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Static

from basalt_worker.console import terminal_safe
from basalt_worker.i18n import tr
from basalt_worker.tui.job_table import LiteralRow
from basalt_worker.tui.messages import Refresh
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill, Sparkline

__all__ = ["HordePane", "SKIPPED_REASONS"]

#: Every value the state does not have is shown as this dash, never as None.
_MISSING = "—"

#: The pane's hint under the kudos figures: the owner's two facts, short enough for 80
#: columns. English baseline; the ``community.horde.hint`` entry mirrors it.
KUDOS_HINT = "Unknown model: half kudos. Unvalidated backend: a third. See skipped reasons."

#: The line shown while the horde's last poll failed. English baseline; mirrored by
#: the ``community.horde.stale`` entry.
STALE_TEXT = "The horde did not answer the last poll; these are the last known values."

#: Bars rendered by the kudos sparkline.
_SPARK_WIDTH = 30

#: Explanations for the skip counters of a text pop. Keys are exactly the reasons
#: ``NoValidRequestFound`` and ``NoValidRequestFoundKobold`` name in ``docs/horde-swagger.json``
#: (the same eleven are listed in ``docs/horde-protocol.md`` §3). A reason outside this
#: table is still shown, explained as "reported by the horde". The wordings shown are
#: the translated ``community.horde.skip.*`` entries, whose English column mirrors
#: these baselines.
SKIPPED_REASONS: dict[str, str] = {
    # NoValidRequestFound
    "worker_id": "the request demands a specific worker",
    "performance": "the request needs a faster worker",
    "nsfw": "the request demands NSFW this worker does not provide",
    "blacklist": "the request contains a word this worker refuses",
    "untrusted": "the request demands a trusted worker",
    "models": "nobody is asking for the advertised model",
    "bridge_version": "requests require a validated backend",
    "kudos": "the requester ran out of kudos",
    # NoValidRequestFoundKobold extension
    "max_context_length": "raise the card limits",
    "max_length": "raise the card limits",
    "matching_softprompt": "the request demands a soft-prompt this worker lacks",
}

#: HordeModes switches that stop this worker getting jobs, as the schema names them.
_BLOCKING_MODES: tuple[tuple[str, str], ...] = (
    ("maintenance_mode", "#mode-maintenance"),
    ("invite_only_mode", "#mode-invite"),
    ("raid_mode", "#mode-raid"),
)

#: The worker-record booleans reported as flags, in display order (schema field names;
#: the flag words shown are the translated ``community.horde.flag.*`` entries).
_FLAG_KEYS: tuple[str, ...] = ("maintenance_mode", "paused", "flagged")

#: Characters allowed in a Textual DOM id (see ``textual.dom.check_identifiers``).
_ID_SAFE = re.compile(r"[^A-Za-z0-9_-]")

#: Prefix of the worker rows' DOM ids.
_ROW_PREFIX = "worker-"


def _dom_fragment(raw: str) -> str:
    """Turn arbitrary data text (a worker id) into a valid DOM id fragment."""
    fragment = _ID_SAFE.sub("-", raw)
    return fragment or "unknown"


def _mapping_list(raw: object) -> list[dict[str, Any]]:
    """The mappings of a state list; entries of any other shape are dropped."""
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def _number(value: object) -> str:
    """A figure with one decimal, or the dash when the state has none (booleans are not figures)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return _MISSING
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def _count(value: object) -> str:
    """A whole-number figure as text, or the dash when the state has none."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return _MISSING
    return str(value)


def _text(value: object) -> str:
    """A text value, or the dash when the state has none (empty counts as none).

    The value is the horde's text (an account name, a news title); the terminal must
    not obey control characters hidden in it, so it goes through ``terminal_safe``.
    """
    if not isinstance(value, str) or not value:
        return _MISSING
    return terminal_safe(value)


def _duration(value: object) -> str:
    """A second count as ``d h``, ``h m``, ``m s`` or ``s``, or the dash without one."""
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return _MISSING
    seconds = int(value)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} m"
    if minutes:
        return f"{minutes} m {secs} s"
    return f"{secs} s"


def _age_text(state: UiState) -> str:
    """The answer age: ``answered 12 s ago`` from the store's stamp, or the never line.

    The store stamps ``horde_last_ok_ts`` with ``time.monotonic()`` (its ``apply`` clock),
    so the age reads that same clock back — an epoch ``time.time()`` read would give a
    nonsense number against it.
    """
    stamp = state.horde_last_ok_ts
    if stamp is None:
        return tr("community.horde.age.never")
    age = max(0.0, time.monotonic() - stamp)
    if age < 90:
        return tr("community.horde.age.seconds", count=round(age))
    if age < 3600:
        return tr("community.horde.age.minutes", count=round(age / 60))
    return tr("community.horde.age.hours", count=round(age / 3600))


def _whole(value: object) -> int | None:
    """An integer count from a payload, or None when the field is absent (a boolean is not a count)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


def _news_text(entry: dict[str, Any]) -> str:
    """One news line pair: the title, then the first line of ``newspiece`` (the schema's content field)."""
    title = _text(entry.get("title"))
    content = entry.get("newspiece")
    lines = content.strip().splitlines() if isinstance(content, str) else []
    first_line = terminal_safe(lines[0].strip()) if lines else _MISSING
    return f"{title}\n{first_line}"


def _skip_wording(reason: object) -> str:
    """The explanation shown for one skip counter, in the session's language.

    A reason the schema table knows takes its translated wording; a reason outside
    the table is explained as reported by the horde.
    """
    if str(reason) in SKIPPED_REASONS:
        return tr(f"community.horde.skip.{reason}")
    return tr("community.horde.skip.unknown")


class HordePane(Pane):
    """The kudos monitor: this session's earnings, the account, the key's workers, the horde."""

    NAME: ClassVar[str] = "horde"
    TITLE: ClassVar[str] = "Horde"

    DEFAULT_CSS = """
    #controls {
        width: 1fr;
    }
    #refresh {
        width: auto;
    }
    #horde-age {
        width: auto;
        height: auto;
        margin-top: 1;
        margin-left: 1;
    }
    #horde-stale {
        width: 1fr;
        height: auto;
        margin-top: 1;
        margin-left: 1;
    }
    .figure {
        max-width: 44;
    }
    #kudos-spark {
        width: auto;
    }
    #account-pills {
        width: 1fr;
    }
    #account-trusted, #account-suspicious, #account-invited {
        width: auto;
        margin-right: 1;
    }
    #workers-list, #skipped-list {
        height: auto;
    }
    #mode-maintenance, #mode-invite, #mode-raid {
        width: auto;
        margin-right: 1;
    }
    """

    def __init__(self, *, id: str | None = None) -> None:  # noqa: A002 - Textual's widget signature
        """Create the horde pane.

        Args:
            id: Optional DOM id.
        """
        super().__init__(id=id)
        self._state: UiState | None = None
        self._account_details_open = False
        self._selected_worker_id: str | None = None  # the selected row's DOM id (local control state)
        self._workers_signature: tuple | None = None  # change detector for the worker rows
        self._skipped_signature: tuple | None = None  # change detector for the skip lines

    # --- composition ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title", markup=False)
        with Horizontal(classes="row", id="controls"):
            yield HotZone(tr("community.horde.title.refresh"), id="refresh", message=lambda: Refresh("horde"))
            yield Static(tr("community.horde.age.never"), id="horde-age", classes="muted", markup=False)
            stale = Static(tr("community.horde.stale"), id="horde-stale", classes="muted", markup=False)
            stale.display = False
            yield stale
        with VerticalScroll(classes="grow"):
            yield Static(tr("community.horde.title.kudos"), classes="section-title", id="kudos-title", markup=False)
            yield Static("", classes="numeric figure", id="kudos-earned", markup=False)
            yield Static("", classes="numeric figure", id="kudos-jobs", markup=False)
            yield Static("", classes="numeric figure", id="kudos-per-job", markup=False)
            yield Static("", classes="numeric figure", id="kudos-per-hour", markup=False)
            yield Static("", classes="numeric figure", id="kudos-last", markup=False)
            yield Sparkline((), width=_SPARK_WIDTH, id="kudos-spark")
            yield Static(tr("community.horde.hint"), classes="muted gap", id="kudos-hint", markup=False)
            yield Static(tr("community.horde.title.account"), classes="section-title", id="account-title", markup=False)
            yield Static("", id="account-name", markup=False)
            yield Static("", id="account-kudos", markup=False)
            with Horizontal(classes="row", id="account-pills"):
                yield Pill("", "neutral", id="account-trusted")
                yield Pill("", "neutral", id="account-suspicious")
                yield Pill("", "neutral", id="account-invited")
            yield ClickableRow((tr("community.horde.toggle.show"),), id="account-details-toggle")
            yield Static("", id="account-breakdown", markup=False)
            yield Static("", classes="gap", id="account-usage", markup=False)
            yield Static(tr("community.horde.empty.account"), classes="muted", id="account-empty", markup=False)
            yield Static(tr("community.horde.title.workers"), classes="section-title", id="workers-title", markup=False)
            header = Static(tr("community.horde.header.workers"), classes="muted", id="workers-header", markup=False)
            header.display = False
            yield header
            with Vertical(id="workers-list"):
                pass
            detail = Static("", id="worker-detail", markup=False)
            detail.display = False
            yield detail
            yield Static(tr("community.horde.empty.workers"), classes="muted", id="workers-empty", markup=False)
            yield Static(tr("community.horde.title.horde"), classes="section-title", id="horde-title", markup=False)
            with Horizontal(classes="row", id="modes-row"):
                maintenance = Pill(tr("community.horde.mode.maintenance"), "warn", id="mode-maintenance")
                maintenance.display = False
                yield maintenance
                invite = Pill(tr("community.horde.mode.invite_only"), "info", id="mode-invite")
                invite.display = False
                yield invite
                raid = Pill(tr("community.horde.mode.raid"), "warn", id="mode-raid")
                raid.display = False
                yield raid
            open_line = Static(tr("community.horde.open"), id="modes-open", markup=False)
            open_line.display = False
            yield open_line
            yield Static(tr("community.horde.modes.empty"), classes="muted", id="modes-empty", markup=False)
            news_1 = Static("", id="news-1", markup=False)
            news_1.display = False
            yield news_1
            news_2 = Static("", classes="gap", id="news-2", markup=False)
            news_2.display = False
            yield news_2
            yield Static(tr("community.horde.title.skipped"), classes="section-title", id="skipped-title", markup=False)
            with Vertical(id="skipped-list"):
                pass
            yield Static(tr("community.horde.empty.skipped"), classes="muted", id="skipped-empty", markup=False)

    # --- state ----------------------------------------------------------------------

    def render_state(self, state: UiState) -> None:
        """Bring every line, pill and list up to date with ``state``; cheap and idempotent."""
        self._state = state
        self.query_one("#horde-age", Static).update(_age_text(state))
        self.query_one("#horde-stale", Static).display = bool(state.horde_stale)
        self._render_kudos(state)
        self._render_account(state)
        self._render_workers(state)
        self._render_horde(state)
        self._render_skipped(state)

    def _render_kudos(self, state: UiState) -> None:
        """The session's kudos figures and the per-minute sparkline."""
        session = state.session
        reward = next((row.reward for row in reversed(state.jobs) if row.reward is not None), None)
        figures = (
            ("#kudos-earned", tr("community.horde.kudos.earned", value=_number(session.get("kudos_total")))),
            (
                "#kudos-jobs",
                tr(
                    "community.horde.kudos.jobs",
                    submitted=_count(session.get("jobs_submitted")),
                    faulted=_count(session.get("jobs_faulted")),
                ),
            ),
            ("#kudos-per-job", tr("community.horde.kudos.per_job", value=_number(session.get("kudos_per_job")))),
            ("#kudos-per-hour", tr("community.horde.kudos.per_hour", value=_number(session.get("kudos_per_hour")))),
            ("#kudos-last", tr("community.horde.kudos.last", value=_number(reward))),
        )
        for widget_id, text in figures:
            self.query_one(widget_id, Static).update(terminal_safe(text))
        series = session.get("kudos_per_minute")
        values = tuple(float(value) for value in series) if isinstance(series, list | tuple) else ()
        self.query_one("#kudos-spark", Sparkline).series = values

    def _render_account(self, state: UiState) -> None:
        """The owner account: name, kudos, the three pills, breakdown and usage.

        Field names per ``UserDetails`` (``docs/horde-swagger.json``): ``username``,
        ``kudos``, ``trusted``, ``suspicious``, ``worker_invited``, ``kudos_details``,
        ``usage`` (``UsageDetails``) and ``contributions`` (``ContributionsDetails``).
        The ``kudos_details`` keys stay literal: they are the schema's own names.
        """
        account = state.account if isinstance(state.account, dict) else None
        has_account = account is not None
        self.query_one("#account-empty", Static).display = not has_account
        for widget_id in ("#account-name", "#account-kudos", "#account-pills", "#account-details-toggle"):
            self.query_one(widget_id).display = has_account
        for widget_id in ("#account-breakdown", "#account-usage"):
            self.query_one(widget_id).display = has_account and self._account_details_open
        if account is None:
            return
        self.query_one("#account-name", Static).update(
            terminal_safe(tr("community.horde.account.username", value=_text(account.get("username"))))
        )
        self.query_one("#account-kudos", Static).update(
            terminal_safe(tr("community.horde.account.kudos", value=_number(account.get("kudos"))))
        )
        trusted = bool(account.get("trusted"))
        # ``suspicious`` and ``worker_invited`` are counts in UserDetails, not booleans.
        # Zero suspicion is not suspicious; zero invitations means this account cannot add workers.
        suspicious_n = _whole(account.get("suspicious")) or 0
        invited_n = _whole(account.get("worker_invited")) or 0
        self.query_one("#account-trusted", Pill).set(
            tr("community.horde.pill.trusted") if trusted else tr("community.horde.pill.not_trusted"),
            "ok" if trusted else "neutral",
        )
        self.query_one("#account-suspicious", Pill).set(
            tr("community.horde.pill.suspicious", count=suspicious_n)
            if suspicious_n
            else tr("community.horde.pill.not_suspicious"),
            "warn" if suspicious_n else "neutral",
        )
        self.query_one("#account-invited", Pill).set(
            tr("community.horde.pill.invited", count=invited_n)
            if invited_n
            else tr("community.horde.pill.not_invited"),
            "warn" if invited_n else "neutral",
        )
        details = account.get("kudos_details")
        breakdown = (
            "\n".join(f"{key}  {_count(value)}" for key, value in details.items())
            if isinstance(details, dict) and details
            else tr("community.horde.account.breakdown.dash")
        )
        self.query_one("#account-breakdown", Static).update(breakdown)
        usage_lines: list[str] = []
        usage = account.get("usage")
        contributions = account.get("contributions")
        if isinstance(usage, dict):
            if usage.get("megapixelsteps") is not None:
                usage_lines.append(tr("community.horde.usage.megapixelsteps", count=_count(usage["megapixelsteps"])))
            if usage.get("requests") is not None:
                usage_lines.append(tr("community.horde.usage.requests", count=_count(usage["requests"])))
        if isinstance(contributions, dict):
            if contributions.get("megapixelsteps") is not None:
                usage_lines.append(
                    tr("community.horde.contributions.megapixelsteps", count=_count(contributions["megapixelsteps"]))
                )
            if contributions.get("fulfillments") is not None:
                usage_lines.append(
                    tr("community.horde.contributions.fulfillments", count=_count(contributions["fulfillments"]))
                )
        self.query_one("#account-usage", Static).update(
            terminal_safe("\n".join(usage_lines) if usage_lines else tr("community.horde.account.usage.dash"))
        )

    # --- workers ----------------------------------------------------------------------

    def _worker_rows_of(self, state: UiState) -> list[dict[str, Any]]:
        """The key's workers as the state carries them (``WorkerPage.workers``)."""
        return _mapping_list(state.workers)

    def _worker_dom_ids(self, workers: list[dict[str, Any]]) -> list[str]:
        """The rows' DOM ids, one per worker, in the state's order."""
        return [_ROW_PREFIX + _dom_fragment(str(worker.get("id", ""))) for worker in workers]

    def _worker_cells(self, worker: dict[str, Any]) -> tuple[str, ...]:
        """A row's short cells: name · online · model · threads.

        The name and the model list are the horde's text; they go through
        :func:`~basalt_worker.console.terminal_safe`.
        """
        online = worker.get("online")
        online_cell = (
            tr("community.horde.cell.online")
            if online is True
            else tr("community.horde.cell.offline")
            if online is False
            else _MISSING
        )
        models = worker.get("models")
        model = (
            terminal_safe(", ".join(str(entry) for entry in models))
            if isinstance(models, list) and models
            else _MISSING
        )
        return (_text(worker.get("name")), online_cell, model, _count(worker.get("threads")))

    def _session_worker_id(self, workers: list[dict[str, Any]], ids: list[str]) -> str | None:
        """The row of the worker this session is running, if that worker is in the list.

        Matched by the horde record's id first, then by the configured name. A list that
        does not contain this session's worker has no preference — the caller falls back
        to the first row.
        """
        record = self._state.worker_record if self._state is not None else None
        if isinstance(record, dict) and record.get("id"):
            target = _ROW_PREFIX + _dom_fragment(str(record["id"]))
            if target in ids:
                return target
        name = None
        if self._state is not None and self._state.settings is not None:
            name = self._state.settings.worker.name
        if name:
            for worker, worker_id in zip(workers, ids, strict=True):
                if worker.get("name") == name:
                    return worker_id
        return None

    def _selected_worker(self, workers: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The worker behind the selection: this session's worker until the user picks another."""
        ids = self._worker_dom_ids(workers)
        if self._selected_worker_id not in ids:
            self._selected_worker_id = self._session_worker_id(workers, ids) or (ids[0] if ids else None)
        if self._selected_worker_id is None:
            return None
        for worker, worker_id in zip(workers, ids, strict=True):
            if worker_id == self._selected_worker_id:
                return worker
        return None

    def _worker_detail(self, worker: dict[str, Any]) -> str:
        """The selected worker's figures, one per line.

        Field names per ``WorkerDetails`` (``docs/horde-swagger.json``): ``uptime``,
        ``requests_fulfilled``, ``uncompleted_jobs``, ``nonconformant_replies``,
        ``performance``, ``kudos_details`` (``WorkerKudosDetails``), the maintenance /
        paused / flagged booleans, and ``messages``.
        """
        kudos = worker.get("kudos_details")
        kudos = kudos if isinstance(kudos, dict) else {}
        messages = worker.get("messages")
        flags = [tr(f"community.horde.flag.{key}") for key in _FLAG_KEYS if worker.get(key) is True]
        lines = [
            tr("community.horde.detail.uptime", value=_duration(worker.get("uptime"))),
            tr("community.horde.detail.fulfilled", value=_count(worker.get("requests_fulfilled"))),
            tr("community.horde.detail.uncompleted", value=_count(worker.get("uncompleted_jobs"))),
            tr("community.horde.detail.nonconformant", value=_count(worker.get("nonconformant_replies"))),
            tr("community.horde.detail.performance", value=_text(worker.get("performance"))),
            tr("community.horde.detail.kudos_generated", value=_number(kudos.get("generated"))),
            tr("community.horde.detail.uptime_kudos", value=_count(kudos.get("uptime"))),
            tr(
                "community.horde.detail.flags",
                flags=", ".join(flags) if flags else tr("community.horde.detail.flags.none"),
            ),
            tr(
                "community.horde.detail.messages",
                value=_count(len(messages)) if isinstance(messages, list) else _MISSING,
            ),
        ]
        return "\n".join(lines)

    def _render_workers(self, state: UiState) -> None:
        """The workers table: header, one row per worker, and the selected worker's figures.

        Before any click the first worker is selected. The rows are rebuilt only when the
        workers change (see :meth:`_rebuild_workers`); a selection click is local state and
        posts nothing.
        """
        workers = self._worker_rows_of(state)
        has_workers = bool(workers)
        self.query_one("#workers-header", Static).display = has_workers
        self.query_one("#worker-detail", Static).display = has_workers
        self.query_one("#workers-empty", Static).display = not has_workers
        if not has_workers:
            self._selected_worker_id = None
            self._workers_signature = None
            return
        selected = self._selected_worker(workers)
        detail = self.query_one("#worker-detail", Static)
        if selected is not None:
            detail.update(self._worker_detail(selected))
        ids = self._worker_dom_ids(workers)
        signature = tuple(
            (worker_id, self._worker_cells(worker)) for worker_id, worker in zip(ids, workers, strict=True)
        )
        if signature == self._workers_signature:
            self._apply_selection()
            return
        self._workers_signature = signature
        rows = []
        for worker, worker_id in zip(workers, ids, strict=True):
            row = LiteralRow(self._worker_cells(worker), id=worker_id)
            row.set_selected(worker_id == self._selected_worker_id)
            rows.append(row)
        self._rebuild_workers(rows)

    @work(exclusive=True, group="horde-workers")
    async def _rebuild_workers(self, rows: list[ClickableRow]) -> None:
        """Swap the worker rows: the removal is awaited, so re-mounted ids can never collide.

        A plain ``remove_children()`` + ``mount()`` pair is not safe from a synchronous
        ``render_state``: the pruning of the old rows completes *after* it returns, and
        re-mounting a row whose id is still held raises ``DuplicateIds``. An exclusive
        worker that awaits the removal before mounting makes the swap atomic; a rebuild
        started while one is running replaces it, and the newest one always completes.
        """
        listing = self.query_one("#workers-list", Vertical)
        await listing.remove_children()
        if rows:
            await listing.mount(*rows)

    def _apply_selection(self) -> None:
        """Carry the ``selected`` highlight on the selected worker row only."""
        for row in self.query_one("#workers-list", Vertical).children:
            row.set_selected(row.id == self._selected_worker_id)

    # --- horde ----------------------------------------------------------------------

    def _render_horde(self, state: UiState) -> None:
        """Whether the horde is in a mode that stops this worker, and the two newest news lines.

        Horde-wide load is deliberately not rendered: this pane monitors this worker.
        """
        modes = state.modes if isinstance(state.modes, dict) else None
        blocking = False
        for key, widget_id in _BLOCKING_MODES:
            on = bool(modes.get(key)) if modes is not None else False
            blocking = blocking or on
            self.query_one(widget_id, Pill).display = on
        self.query_one("#modes-open", Static).display = modes is not None and not blocking
        self.query_one("#modes-empty", Static).display = modes is None
        news = _mapping_list(state.news)[:2]  # the horde lists newest first: the two newest lead
        for index, widget_id in enumerate(("#news-1", "#news-2")):
            widget = self.query_one(widget_id, Static)
            widget.display = index < len(news)
            if index < len(news):
                widget.update(_news_text(news[index]))

    # --- skipped reasons ---------------------------------------------------------------

    def _render_skipped(self, state: UiState) -> None:
        """One line per skip counter, count descending, then by name."""
        skipped = state.skipped
        self.query_one("#skipped-empty", Static).display = not skipped
        entries = sorted(skipped.items(), key=_skip_sort_key)
        signature = tuple(entries)
        if signature == self._skipped_signature:
            return
        self._skipped_signature = signature
        listing = self.query_one("#skipped-list", Vertical)
        listing.remove_children()  # the lines carry no DOM ids: the swap cannot collide
        lines = [
            terminal_safe(
                tr("community.horde.skip.line", reason=str(reason), count=count, wording=_skip_wording(reason))
            )
            for reason, count in entries
        ]
        if lines:
            listing.mount(*[Static(line, markup=False) for line in lines])

    # --- gestures ---------------------------------------------------------------------

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        """Select a clicked worker row (local state only — no message is posted)."""
        zone_id = event.hot_zone.id or ""
        if zone_id == "account-details-toggle" and self._state is not None:
            self._account_details_open = not self._account_details_open
            self.query_one("#account-details-toggle", ClickableRow).cells = (
                tr("community.horde.toggle.hide" if self._account_details_open else "community.horde.toggle.show"),
            )
            self._render_account(self._state)
            return
        if not zone_id.startswith(_ROW_PREFIX):
            return
        self._selected_worker_id = zone_id
        if self._state is None:
            return
        workers = self._worker_rows_of(self._state)
        if not workers:
            return
        selected = self._selected_worker(workers)  # re-validates the selection
        if selected is not None:
            self.query_one("#worker-detail", Static).update(self._worker_detail(selected))
        self._apply_selection()


def _skip_sort_key(entry: tuple[str, int]) -> tuple[int, str]:
    """Count descending, then by name."""
    reason, count = entry
    return (-count, str(reason))
