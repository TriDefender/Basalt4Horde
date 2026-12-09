"""Refresh the committed AI Horde swagger snapshot (``docs/horde-swagger.json``).

The contract tests are written against a snapshot of the horde's API document, so the
snapshot must be refreshable when the upstream API drifts. This script downloads the
document, reports what changed relative to the committed snapshot, and (unless
``--check`` is given) rewrites the snapshot atomically.

Usage::

    uv run python scripts/fetch_swagger.py                 # refresh + print a change summary
    uv run python scripts/fetch_swagger.py --check         # report only; exit 1 when it drifted
    uv run python scripts/fetch_swagger.py --help          # flag reference

Exit codes: 0 = up to date (or refreshed), 1 = ``--check`` detected drift, 2 = the
download failed or the downloaded document is invalid.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

_REPO_ROOT = Path(__file__).resolve().parents[1]

try:
    from basalt_worker.constants import USER_AGENT
except ModuleNotFoundError:  # direct execution: sys.path[0] is scripts/, not the repo root
    sys.path.insert(0, str(_REPO_ROOT))
    from basalt_worker.constants import USER_AGENT  # noqa: E402

__all__ = [
    "DEFAULT_OUTPUT",
    "SWAGGER_URL",
    "fetch_swagger",
    "main",
    "summarise_changes",
    "write_snapshot",
]

SWAGGER_URL = "https://aihorde.net/api/swagger.json"
DEFAULT_OUTPUT: Path = _REPO_ROOT / "docs" / "horde-swagger.json"

_HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})
_MISSING = object()


def fetch_swagger(
    url: str = SWAGGER_URL,
    *,
    timeout: float = 30.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Download and validate the horde API document.

    Uses a blocking :class:`httpx.Client` (this is a script, not the async runtime) that
    sends the program's :data:`~basalt_worker.constants.USER_AGENT`. A non-2xx answer
    raises :class:`httpx.HTTPStatusError`. A body that is not a JSON object, or one
    without a ``paths`` object or without a ``swagger``/``openapi`` key, raises
    :class:`ValueError` naming what is wrong.
    """
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=timeout, transport=transport) as client:
        response = client.get(url)
        response.raise_for_status()
        try:
            document = response.json()
        except ValueError as exc:  # json.JSONDecodeError subclasses ValueError
            raise ValueError(f"swagger response body is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"swagger document must be a JSON object, got {type(document).__name__}")
    if not isinstance(document.get("paths"), dict):
        raise ValueError('swagger document has no "paths" object')
    if "swagger" not in document and "openapi" not in document:
        raise ValueError('swagger document has neither a "swagger" nor an "openapi" key')
    return document


def summarise_changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Return deterministic, sorted, human-readable change lines; ``[]`` when equal.

    One line per version change (``version 2.6 -> 2.7``), per added/removed
    path+method (``added GET /v2/...``), per operation whose object changed, naming
    which top-level operation keys differ (``changed GET /v2/x: parameters,
    responses``), and per added/removed/changed definition. Definitions are read from
    ``definitions`` (Swagger 2.0) or ``components.schemas`` (OpenAPI 3). The output
    never depends on the input dicts' key order.
    """
    lines: list[str] = []
    old_version, new_version = _info_version(old), _info_version(new)
    if old_version != new_version:
        lines.append(f"version {old_version} -> {new_version}")

    old_paths = _mapping(old, "paths")
    new_paths = _mapping(new, "paths")
    for path in sorted(old_paths.keys() | new_paths.keys()):
        old_ops = _operations(old_paths.get(path))
        new_ops = _operations(new_paths.get(path))
        for method in sorted(old_ops.keys() | new_ops.keys()):
            if method not in new_ops:
                lines.append(f"removed {method.upper()} {path}")
            elif method not in old_ops:
                lines.append(f"added {method.upper()} {path}")
            elif old_ops[method] != new_ops[method]:
                changed = _changed_keys(old_ops[method], new_ops[method])
                lines.append(f"changed {method.upper()} {path}: {', '.join(changed)}")

    old_defs, new_defs = _definitions(old), _definitions(new)
    for name in sorted(old_defs.keys() | new_defs.keys()):
        if name not in new_defs:
            lines.append(f"removed definition {name}")
        elif name not in old_defs:
            lines.append(f"added definition {name}")
        elif old_defs[name] != new_defs[name]:
            lines.append(f"changed definition {name}")
    return sorted(lines)


def write_snapshot(document: dict[str, Any], path: Path) -> Path:
    """Write ``document`` to ``path`` atomically as compact JSON.

    The payload (``json.dumps`` with ``separators=(",", ":")`` and default escaping,
    matching the committed snapshot's existing form) is written to a temp file in the
    target directory, then moved into place with :func:`os.replace`. On any failure the
    temp file is removed and the target is left untouched.
    """
    payload = json.dumps(document, separators=(",", ":")).encode("utf-8")
    handle_fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle_fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return path


def main(argv: list[str] | None = None) -> int:
    """Fetch, report changes against the existing snapshot, and write it.

    Default: fetch, print the change summary against the existing file (when there is
    one and it parses), write the snapshot, return 0. ``--check``: fetch, print the
    summary, write nothing; return 0 when identical, 1 when it differs. A failed
    download or an invalid document prints the reason to stderr and returns 2.
    """
    parser = argparse.ArgumentParser(description="Refresh the AI Horde swagger snapshot in docs/.")
    parser.add_argument("--url", default=SWAGGER_URL, help="URL of the swagger/OpenAPI document.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Path of the snapshot file to write (default: docs/horde-swagger.json).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Only report changes; exit 1 when the document differs from the snapshot.",
    )
    args = parser.parse_args(argv)

    try:
        document = fetch_swagger(args.url)
    except (httpx.HTTPError, ValueError) as exc:
        print(f"failed to fetch swagger document: {exc}", file=sys.stderr)
        return 2

    existing = _load_snapshot(args.output)
    lines = summarise_changes(existing, document) if existing is not None else []
    for line in lines:
        print(line)

    if args.check:
        if existing is None:
            print(f"no parsable existing snapshot at {args.output}", file=sys.stderr)
            return 1
        return 1 if lines else 0
    write_snapshot(document, args.output)
    return 0


def _info_version(document: dict[str, Any]) -> Any:
    """The ``info.version`` value, or ``None`` when absent; formatted as-is in the line."""
    info = document.get("info")
    return info.get("version") if isinstance(info, dict) else None


def _mapping(document: dict[str, Any], key: str) -> dict[str, Any]:
    value = document.get(key)
    return value if isinstance(value, dict) else {}


def _definitions(document: dict[str, Any]) -> dict[str, Any]:
    """The named models of a document: ``definitions`` or, for OpenAPI 3, ``components.schemas``."""
    definitions = _mapping(document, "definitions")
    if definitions:
        return definitions
    return _mapping(_mapping(document, "components"), "schemas")


def _operations(path_item: Any) -> dict[str, Any]:
    """Only the HTTP-method entries of a path item; path-level keys (e.g. ``parameters``) excluded."""
    if not isinstance(path_item, dict):
        return {}
    return {key: value for key, value in path_item.items() if key in _HTTP_METHODS}


def _changed_keys(old_operation: dict[str, Any], new_operation: dict[str, Any]) -> list[str]:
    """Top-level operation keys whose value differs (absent vs present counts as a difference)."""
    return sorted(
        key
        for key in old_operation.keys() | new_operation.keys()
        if old_operation.get(key, _MISSING) != new_operation.get(key, _MISSING)
    )


def _load_snapshot(path: Path) -> dict[str, Any] | None:
    """The parsed snapshot at ``path``, or ``None`` when missing, unreadable, or not a JSON object."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        loaded = json.loads(text)
    except ValueError:
        return None
    return loaded if isinstance(loaded, dict) else None


if __name__ == "__main__":
    sys.exit(main())
