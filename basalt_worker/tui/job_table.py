"""Shared table display: the job-table column layout and the literal row widget.

:func:`job_cells` / :func:`job_header` lay out the job columns Dashboard and Jobs share.
:class:`LiteralRow` is the row every table of outside text uses (jobs, the horde's
workers): it renders its cells **literally**. ``ClickableRow`` escapes its cells for
Textual markup and lets the parser decide what is a tag — and a tag the parser does not
know (``[System]``, ``[INST]``, a model name in brackets) is silently dropped from the
display. Table cells carry text that came from outside (a job id, a requested model
name, a fault reason, a worker's name), so the row returns a ``Content`` from
``render()`` instead: a Visual the framework takes as it is, with the markup parser out
of the picture entirely.
"""

from __future__ import annotations

from rich.cells import cell_len, set_cell_size
from textual.app import RenderResult
from textual.content import Content

from basalt_worker.i18n import tr
from basalt_worker.tui.widgets import ClickableRow

_COLUMNS = (("state", 9), ("kind", 6), ("model", 12), ("duration", 8), ("reward", 6), ("fault", 16))

#: Every job state the store can put on a row; anything else is shown verbatim.
_JOB_STATES = ("running", "submitted", "faulted", "cancelled", "abandoned")


def job_state_label(state: str) -> str:
    """The display word for a job state; unknown runtime values stay verbatim."""
    return tr(f"activity.job_state.{state}") if state in _JOB_STATES else state


def state_width() -> int:
    """Reserve enough terminal cells for the localized state, including wide glyphs."""
    return max(9, *(cell_len(job_state_label(state)) for state in _JOB_STATES))


def job_cells(values: tuple[str, ...]) -> tuple[str, ...]:
    cells = []
    for (name, width), value in zip(_COLUMNS, values, strict=True):
        if name == "state":
            width = state_width()
        if cell_len(value) > width:
            value = set_cell_size(value, width - 1) + "…"
        padding = " " * (width - cell_len(value))
        cells.append(padding + value if name in ("duration", "reward") else value + padding)
    return tuple(cells)


def job_header() -> str:
    """The column header line, translated at display time — never locked in at import."""
    return "  ".join(job_cells(tuple(tr(f"activity.column.{name}") for name, _ in _COLUMNS)))


class LiteralRow(ClickableRow):
    """A table row whose cells show exactly as they are — no markup, nothing swallowed."""

    def render(self) -> RenderResult:
        """The cells joined by two spaces, as literal text."""
        return Content("  ".join(str(cell) for cell in self.cells))
