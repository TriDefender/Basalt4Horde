"""Unit tests for scripts/fetch_swagger.py — no network (G8): everything runs through httpx.MockTransport."""

from __future__ import annotations

import copy
import json
import os
from typing import Any

import httpx
import pytest

from basalt_worker.constants import USER_AGENT
from scripts.fetch_swagger import DEFAULT_OUTPUT, fetch_swagger, main, summarise_changes, write_snapshot

BASE_DOC: dict[str, Any] = {
    "swagger": "2.0",
    "info": {"title": "AI Horde", "version": "2.6"},
    "paths": {
        "/v2/generate/text/pop": {"post": {"operationId": "pop", "parameters": [], "responses": {"200": {}}}},
        "/v2/status": {"get": {"operationId": "status", "responses": {"200": {}}}},
    },
    "definitions": {
        "GenerationInput": {"type": "object"},
        "GenerationOutput": {"type": "object"},
    },
}

OPENAPI3_DOC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "AI Horde", "version": "3.0"},
    "paths": {"/v2/status": {"get": {"operationId": "status", "responses": {"200": {"description": "ok"}}}}},
    "components": {"schemas": {"Status": {"type": "object"}}},
}


def _doc() -> dict[str, Any]:
    return copy.deepcopy(BASE_DOC)


def _serving_transport(
    body: bytes, status_code: int = 200, seen: list[httpx.Request] | None = None
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status_code, content=body)

    return httpx.MockTransport(handler)


def _reversed_deep(value: Any) -> Any:
    """A copy with every dict's key insertion order reversed (equality must not care)."""
    if isinstance(value, dict):
        return {key: _reversed_deep(item) for key, item in reversed(list(value.items()))}
    if isinstance(value, list):
        return [_reversed_deep(item) for item in value]
    return value


# --- fetch_swagger -----------------------------------------------------------------------------


def test_fetch_swagger_returns_valid_swagger2_document() -> None:
    body = json.dumps(BASE_DOC).encode("utf-8")
    url = "https://example.test/swagger.json"
    document = fetch_swagger(url, transport=_serving_transport(body))
    assert document == BASE_DOC


def test_fetch_swagger_accepts_openapi3_document() -> None:
    body = json.dumps(OPENAPI3_DOC).encode("utf-8")
    document = fetch_swagger("https://example.test/openapi.json", transport=_serving_transport(body))
    assert document == OPENAPI3_DOC


def test_fetch_swagger_rejects_non_json_body() -> None:
    transport = _serving_transport(b"<html>gateway timeout</html>")
    with pytest.raises(ValueError, match="not valid JSON"):
        fetch_swagger("https://example.test/swagger.json", transport=transport)


def test_fetch_swagger_rejects_json_without_paths() -> None:
    body = json.dumps({"swagger": "2.0", "info": {"version": "2.6"}}).encode("utf-8")
    with pytest.raises(ValueError, match="paths"):
        fetch_swagger("https://example.test/swagger.json", transport=_serving_transport(body))


def test_fetch_swagger_rejects_json_without_swagger_or_openapi() -> None:
    body = json.dumps({"paths": {}}).encode("utf-8")
    with pytest.raises(ValueError, match="swagger.*openapi"):
        fetch_swagger("https://example.test/swagger.json", transport=_serving_transport(body))


def test_fetch_swagger_rejects_non_object_json() -> None:
    body = json.dumps(["not", "an", "object"]).encode("utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        fetch_swagger("https://example.test/swagger.json", transport=_serving_transport(body))


def test_fetch_swagger_raises_http_status_error_on_500() -> None:
    transport = _serving_transport(b"boom", status_code=500)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        fetch_swagger("https://example.test/swagger.json", transport=transport)
    assert excinfo.value.response.status_code == 500


def test_fetch_swagger_sends_the_program_user_agent() -> None:
    seen: list[httpx.Request] = []
    body = json.dumps(BASE_DOC).encode("utf-8")
    fetch_swagger("https://example.test/swagger.json", transport=_serving_transport(body, seen=seen))
    assert seen[0].headers["user-agent"] == USER_AGENT


# --- summarise_changes --------------------------------------------------------------------------


def test_summarise_changes_equal_documents_is_empty() -> None:
    assert summarise_changes(BASE_DOC, _doc()) == []


def test_summarise_changes_reports_every_kind_in_sorted_order() -> None:
    old = _doc()
    new = _doc()
    new["info"]["version"] = "2.7"
    new["paths"]["/v2/generate/text/pop"]["post"]["parameters"] = [{"name": "models"}]
    new["paths"]["/v2/generate/text/pop"]["get"] = {"operationId": "pop_models"}
    new["paths"]["/v2/status/health"] = {"get": {"operationId": "health"}}
    del new["paths"]["/v2/status"]
    new["definitions"]["GenerationInput"]["type"] = "string"
    new["definitions"]["ChatProgressDelta"] = {"type": "object"}
    del new["definitions"]["GenerationOutput"]

    result = summarise_changes(old, new)
    expected = [
        "added GET /v2/generate/text/pop",
        "added GET /v2/status/health",
        "added definition ChatProgressDelta",
        "changed POST /v2/generate/text/pop: parameters",
        "changed definition GenerationInput",
        "removed GET /v2/status",
        "removed definition GenerationOutput",
        "version 2.6 -> 2.7",
    ]
    assert result == expected
    assert result == sorted(result)


def test_summarise_changes_version_line_alone() -> None:
    new = _doc()
    new["info"]["version"] = "2.7"
    assert summarise_changes(BASE_DOC, new) == ["version 2.6 -> 2.7"]


def test_summarise_changes_operation_changed_in_parameters_only() -> None:
    old, new = _doc(), _doc()
    old["paths"]["/v2/generate/text/pop"]["post"]["parameters"] = [{"name": "models"}]
    assert summarise_changes(old, new) == ["changed POST /v2/generate/text/pop: parameters"]


def test_summarise_changes_definitions_under_components_schemas() -> None:
    old, new = copy.deepcopy(OPENAPI3_DOC), copy.deepcopy(OPENAPI3_DOC)
    new["components"]["schemas"]["Job"] = {"type": "object"}
    del new["components"]["schemas"]["Status"]
    new["components"]["schemas"]["Delta"] = {"type": "object"}
    result = summarise_changes(old, new)
    expected = sorted(["added definition Delta", "added definition Job", "removed definition Status"])
    assert result == expected


def test_summarise_changes_added_and_removed_paths() -> None:
    old, new = _doc(), _doc()
    new["paths"]["/v2/status/health"] = {"get": {"operationId": "health"}}
    del new["paths"]["/v2/status"]
    assert summarise_changes(old, new) == sorted(["added GET /v2/status/health", "removed GET /v2/status"])


def test_summarise_changes_independent_of_dict_order() -> None:
    old, new = _doc(), _doc()
    new["info"]["version"] = "2.7"
    new["paths"]["/v2/status"]["get"]["responses"] = {"200": {"description": "ok"}}
    assert summarise_changes(_reversed_deep(old), _reversed_deep(new)) == summarise_changes(old, new)


# --- write_snapshot -----------------------------------------------------------------------------


def test_write_snapshot_writes_compact_json_byte_for_byte(tmp_path: Any) -> None:
    document = {"b": [1, 2], "a": {"nested": "é"}}
    out = tmp_path / "snapshot.json"
    assert write_snapshot(document, out) == out
    assert out.read_bytes() == json.dumps(document, separators=(",", ":")).encode("utf-8")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["snapshot.json"]  # no temp file left


def test_write_snapshot_failed_replace_leaves_original_and_no_temp_file(tmp_path: Any, monkeypatch: Any) -> None:
    out = tmp_path / "snapshot.json"
    out.write_bytes(b"original")

    def failing_replace(src: Any, dst: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError, match="replace failed"):
        write_snapshot({"a": 1}, out)
    assert out.read_bytes() == b"original"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["snapshot.json"]  # no temp file left


# --- the committed snapshot ---------------------------------------------------------------------


def test_committed_snapshot_compared_with_itself_is_unchanged() -> None:
    snapshot = json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))
    assert summarise_changes(snapshot, snapshot) == []


def test_default_output_points_at_the_snapshot_file() -> None:
    assert DEFAULT_OUTPUT.name == "horde-swagger.json"


# --- main ----------------------------------------------------------------------------------------


def _patch_fetch(monkeypatch: Any, document: dict[str, Any] | None = None, error: Exception | None = None) -> None:
    def fake_fetch(url: str, **kwargs: Any) -> dict[str, Any]:
        if error is not None:
            raise error
        return copy.deepcopy(document or {})

    monkeypatch.setattr("scripts.fetch_swagger.fetch_swagger", fake_fetch)


def _patch_write(monkeypatch: Any, calls: list[Any]) -> None:
    def fake_write(document: dict[str, Any], path: Any) -> Any:
        calls.append(path)
        return path

    monkeypatch.setattr("scripts.fetch_swagger.write_snapshot", fake_write)


def test_main_check_identical_snapshot_returns_zero_and_writes_nothing(
    tmp_path: Any, monkeypatch: Any, capsys: Any
) -> None:
    out = tmp_path / "horde-swagger.json"
    out.write_bytes(json.dumps(BASE_DOC, separators=(",", ":")).encode("utf-8"))
    _patch_fetch(monkeypatch, BASE_DOC)
    writes: list[Any] = []
    _patch_write(monkeypatch, writes)
    assert main(["--check", "--output", str(out)]) == 0
    assert writes == []
    assert capsys.readouterr().out == ""


def test_main_check_different_snapshot_returns_one_and_writes_nothing(
    tmp_path: Any, monkeypatch: Any, capsys: Any
) -> None:
    out = tmp_path / "horde-swagger.json"
    out.write_bytes(json.dumps(BASE_DOC, separators=(",", ":")).encode("utf-8"))
    changed = _doc()
    changed["info"]["version"] = "2.7"
    _patch_fetch(monkeypatch, changed)
    writes: list[Any] = []
    _patch_write(monkeypatch, writes)
    assert main(["--check", "--output", str(out)]) == 1
    assert writes == []
    assert "version 2.6 -> 2.7" in capsys.readouterr().out


def test_main_default_run_writes_snapshot(tmp_path: Any, monkeypatch: Any) -> None:
    out = tmp_path / "x.json"
    _patch_fetch(monkeypatch, BASE_DOC)
    assert main(["--output", str(out)]) == 0
    assert out.read_bytes() == json.dumps(BASE_DOC, separators=(",", ":")).encode("utf-8")


def test_main_failed_download_reports_to_stderr_and_returns_two(tmp_path: Any, monkeypatch: Any, capsys: Any) -> None:
    _patch_fetch(monkeypatch, error=httpx.ConnectError("connection refused"))
    assert main(["--output", str(tmp_path / "x.json")]) == 2
    assert "connection refused" in capsys.readouterr().err


def test_main_invalid_document_reports_to_stderr_and_returns_two(tmp_path: Any, monkeypatch: Any, capsys: Any) -> None:
    _patch_fetch(monkeypatch, error=ValueError('swagger document has no "paths" object'))
    assert main(["--output", str(tmp_path / "x.json")]) == 2
    assert "paths" in capsys.readouterr().err


def test_main_help_lists_flags(capsys: Any) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    usage = capsys.readouterr().out
    for flag in ("--url", "--output", "--check"):
        assert flag in usage
