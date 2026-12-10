"""Shared column layout for Dashboard and Jobs."""

from rich.cells import cell_len, set_cell_size

_COLUMNS = (("state", 9), ("kind", 6), ("model", 12), ("duration", 8), ("reward", 6), ("fault", 16))


def job_cells(values: tuple[str, ...]) -> tuple[str, ...]:
    cells = []
    for (name, width), value in zip(_COLUMNS, values, strict=True):
        if cell_len(value) > width:
            value = set_cell_size(value, width - 1) + "…"
        padding = " " * (width - cell_len(value))
        cells.append(padding + value if name in ("duration", "reward") else value + padding)
    return tuple(cells)


JOB_HEADER = "  ".join(job_cells(tuple(name for name, _ in _COLUMNS)))
