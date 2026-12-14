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
from basalt_worker.tui.job_table import LiteralRow
from basalt_worker.tui.messages import Refresh
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill, Sparkline

__all__ = ["HordePane", "SKIPPED_REASONS"]

#: Every value the state does not have is shown as this dash, never as None.
_MISSING = "—"

#: The pane's hint under the kudos figures: the owner's two facts, short enough for 80 columns.
KUDOS_HINT = "Unknown model: half kudos. Unvalidated backend: a third. See skipped reasons."

#: The line shown while the horde's last poll failed.
STALE_TEXT = "The horde did not answer the last poll; these are the last known values."

#: Shown instead of the account block while no account has arrived.
ACCOUNT_EMPTY = "No account yet: set a horde API key, or wait for the horde's first answer."

#: Shown instead of the workers table while the key has no workers.
WORKERS_EMPTY = "No workers on this key yet."

#: The workers table's header, over the short cells every row shows.
WORKERS_HEADER = "name  online  model  threads"

#: Shown while the modes are known and neither special mode is on.
MODES_OPEN = "The horde is open."

#: Shown while no modes answer has arrived.
MODES_EMPTY = "no answer yet"

#: Shown instead of the skipped lines while nothing was skipped.
SKIPPED_EMPTY = "Nothing was skipped yet."

#: Bars rendered by the kudos sparkline.
_SPARK_WIDTH = 30

#: Explanations for the skip counters of a text pop. Keys are exactly the reasons
#: ``NoValidRequestFound`` and ``NoValidRequestFoundKobold`` name in ``docs/horde-swagger.json``
#: (the same eleven are listed in ``docs/horde-protocol.md`` §3). A reason outside this
#: table is still shown, explained as "reported by the horde".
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

#: The explanation for a reason outside :data:`SKIPPED_REASONS`.
_UNKNOWN_SKIP = "reported by the horde"

#: HordeModes switches that stop this worker getting jobs, as the schema names them.
_BLOCKING_MODES: tuple[tuple[str, str], ...] = (
    ("maintenance_mode", "#mode-maintenance"),
    ("invite_only_mode", "#mode-invite"),
    ("raid_mode", "#mode-raid"),
)

#: The worker-record booleans reported as flags, in display order.
_FLAG_KEYS: tuple[tuple[str, str], ...] = (
    ("maintenance", "maintenance_mode"),
    ("paused", "paused"),
    ("flagged", "flagged"),
)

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
        return "never answered yet"
    age = max(0.0, time.monotonic() - stamp)
    if age < 90:
        return f"answered {round(age)} s ago"
    if age < 3600:
        return f"answered {round(age / 60)} m ago"
    return f"answered {round(age / 3600)} h ago"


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
        # Every line here is data, not decoration: markup is off so the horde's text
        # (an account name, a news line, a worker figure) shows exactly as it is.
        yield Static(self.TITLE, classes="section-title", id="pane-title", markup=False)
        with Horizontal(classes="row", id="controls"):
            yield HotZone("Refresh", id="refresh", message=lambda: Refresh("horde"))
            yield Static("never answered yet", id="horde-age", classes="muted", markup=False)
            stale = Static(STALE_TEXT, id="horde-stale", classes="muted", markup=False)
            stale.display = False
            yield stale
        with VerticalScroll(classes="grow"):
            yield Static("Kudos", classes="section-title", id="kudos-title", markup=False)
            yield Static("", classes="numeric figure", id="kudos-earned", markup=False)
            yield Static("", classes="numeric figure", id="kudos-jobs", markup=False)
            yield Static("", classes="numeric figure", id="kudos-per-job", markup=False)
            yield Static("", classes="numeric figure", id="kudos-per-hour", markup=False)
            yield Static("", classes="numeric figure", id="kudos-last", markup=False)
            yield Sparkline((), width=_SPARK_WIDTH, id="kudos-spark")
            yield Static(KUDOS_HINT, classes="muted gap", id="kudos-hint", markup=False)
            yield Static("Account", classes="section-title", id="account-title", markup=False)
            yield Static("", id="account-name", markup=False)
            yield Static("", id="account-kudos", markup=False)
            with Horizontal(classes="row", id="account-pills"):
                yield Pill("", "neutral", id="account-trusted")
                yield Pill("", "neutral", id="account-suspicious")
                yield Pill("", "neutral", id="account-invited")
            yield ClickableRow(("Show account breakdown",), id="account-details-toggle")
            yield Static("", id="account-breakdown", markup=False)
            yield Static("", classes="gap", id="account-usage", markup=False)
            yield Static(ACCOUNT_EMPTY, classes="muted", id="account-empty", markup=False)
            yield Static("Your workers", classes="section-title", id="workers-title", markup=False)
            header = Static(WORKERS_HEADER, classes="muted", id="workers-header", markup=False)
            header.display = False
            yield header
            with Vertical(id="workers-list"):
                pass
            detail = Static("", id="worker-detail", markup=False)
            detail.display = False
            yield detail
            yield Static(WORKERS_EMPTY, classes="muted", id="workers-empty", markup=False)
            yield Static("Horde", classes="section-title", id="horde-title", markup=False)
            with Horizontal(classes="row", id="modes-row"):
                maintenance = Pill("maintenance", "warn", id="mode-maintenance")
                maintenance.display = False
                yield maintenance
                invite = Pill("invite only", "info", id="mode-invite")
                invite.display = False
                yield invite
                raid = Pill("raid", "warn", id="mode-raid")
                raid.display = False
                yield raid
            open_line = Static(MODES_OPEN, id="modes-open", markup=False)
            open_line.display = False
            yield open_line
            yield Static(MODES_EMPTY, classes="muted", id="modes-empty", markup=False)
            news_1 = Static("", id="news-1", markup=False)
            news_1.display = False
            yield news_1
            news_2 = Static("", classes="gap", id="news-2", markup=False)
            news_2.display = False
            yield news_2
            yield Static("Skipped reasons", classes="section-title", id="skipped-title", markup=False)
            with Vertical(id="skipped-list"):
                pass
            yield Static(SKIPPED_EMPTY, classes="muted", id="skipped-empty", markup=False)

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
            ("#kudos-earned", "earned this session", _number(session.get("kudos_total"))),
            (
                "#kudos-jobs",
                "jobs",
                f"{_count(session.get('jobs_submitted'))} submitted · {_count(session.get('jobs_faulted'))} faulted",
            ),
            ("#kudos-per-job", "kudos per job", _number(session.get("kudos_per_job"))),
            ("#kudos-per-hour", "kudos per hour", _number(session.get("kudos_per_hour"))),
            ("#kudos-last", "last reward", _number(reward)),
        )
        for widget_id, label, value in figures:
            self.query_one(widget_id, Static).update(f"{label}  {value}")
        series = session.get("kudos_per_minute")
        values = tuple(float(value) for value in series) if isinstance(series, list | tuple) else ()
        self.query_one("#kudos-spark", Sparkline).series = values

    def _render_account(self, state: UiState) -> None:
        """The owner account: name, kudos, the three pills, breakdown and usage.

        Field names per ``UserDetails`` (``docs/horde-swagger.json``): ``username``,
        ``kudos``, ``trusted``, ``suspicious``, ``worker_invited``, ``kudos_details``,
        ``usage`` (``UsageDetails``) and ``contributions`` (``ContributionsDetails``).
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
        self.query_one("#account-name", Static).update(f"username  {_text(account.get('username'))}")
        self.query_one("#account-kudos", Static).update(f"kudos  {_number(account.get('kudos'))}")
        trusted = bool(account.get("trusted"))
        # ``suspicious`` and ``worker_invited`` are counts in UserDetails, not booleans.
        # Zero suspicion is not suspicious; zero invitations means this account cannot add workers.
        suspicious_n = _whole(account.get("suspicious")) or 0
        invited_n = _whole(account.get("worker_invited")) or 0
        self.query_one("#account-trusted", Pill).set(
            "trusted" if trusted else "not trusted", "ok" if trusted else "neutral"
        )
        self.query_one("#account-suspicious", Pill).set(
            f"suspicious {suspicious_n}" if suspicious_n else "not suspicious",
            "warn" if suspicious_n else "neutral",
        )
        self.query_one("#account-invited", Pill).set(
            f"invited {invited_n}" if invited_n else "not invited",
            "warn" if invited_n else "neutral",
        )
        details = account.get("kudos_details")
        breakdown = (
            "\n".join(f"{key}  {_count(value)}" for key, value in details.items())
            if isinstance(details, dict) and details
            else "breakdown  —"
        )
        self.query_one("#account-breakdown", Static).update(breakdown)
        usage_lines: list[str] = []
        usage = account.get("usage")
        contributions = account.get("contributions")
        if isinstance(usage, dict):
            if usage.get("megapixelsteps") is not None:
                usage_lines.append(f"usage megapixelsteps  {_count(usage['megapixelsteps'])}")
            if usage.get("requests") is not None:
                usage_lines.append(f"usage requests  {_count(usage['requests'])}")
        if isinstance(contributions, dict):
            if contributions.get("megapixelsteps") is not None:
                usage_lines.append(f"contributions megapixelsteps  {_count(contributions['megapixelsteps'])}")
            if contributions.get("fulfillments") is not None:
                usage_lines.append(f"contributions fulfillments  {_count(contributions['fulfillments'])}")
        self.query_one("#account-usage", Static).update("\n".join(usage_lines) if usage_lines else "usage  —")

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
        online_cell = "online" if online is True else "offline" if online is False else _MISSING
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
        flags = [word for word, key in _FLAG_KEYS if worker.get(key) is True]
        lines = [
            f"uptime  {_duration(worker.get('uptime'))}",
            f"fulfilled  {_count(worker.get('requests_fulfilled'))}",
            f"uncompleted  {_count(worker.get('uncompleted_jobs'))}",
            f"nonconformant  {_count(worker.get('nonconformant_replies'))}",
            f"performance  {_text(worker.get('performance'))}",
            f"kudos generated  {_number(kudos.get('generated'))}",
            f"uptime kudos  {_count(kudos.get('uptime'))}",
            "flags  " + (", ".join(flags) if flags else "no flags"),
            f"messages  {_count(len(messages)) if isinstance(messages, list) else _MISSING}",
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
            terminal_safe(f"{reason} ×{count} — {SKIPPED_REASONS.get(str(reason), _UNKNOWN_SKIP)}")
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
                "Hide account breakdown" if self._account_details_open else "Show account breakdown",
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
