"""A permissive JSON Schema subset validator for strict structured outputs.

The horde declares the `structured_output_enforced` chat feature only for strict
`json_schema` response formats, so the bridge only needs the keywords a strict
schema uses (plan §1.2). Unknown keywords are ignored, exactly as the legacy
bridge did, and validation stops collecting errors after five.
"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_ERRORS = 5
MAX_ARRAY_ITEMS = 64


def json_type_ok(value: Any, t: str) -> bool:
    """Whether `value` is of JSON type `t`; JSON booleans are never numbers/integers."""
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "string":
        return isinstance(value, str)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "null":
        return value is None
    return True


def validate_schema(value: Any, schema: Any, path: str = "$", errors: list[str] | None = None) -> list[str]:
    """Check a value against the JSON Schema subset the horde's strict outputs use.

    Supports type (str or list), const, enum, anyOf/oneOf/allOf, object
    properties/required/additionalProperties/minProperties/maxProperties, array
    items (first 64 elements)/minItems/maxItems/uniqueItems, string bounds and
    pattern, and number bounds/multipleOf. Unknown keywords are ignored; at most
    five errors are collected; a non-dict schema returns `errors` unchanged.
    """
    if errors is None:
        errors = []
    if len(errors) >= MAX_ERRORS or not isinstance(schema, dict):
        return errors

    def err(msg: str) -> None:
        if len(errors) < MAX_ERRORS:
            errors.append(f"{path}: {msg}")

    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(json_type_ok(value, t) for t in types):
            err(f"expected {'/'.join(types)}, got {type(value).__name__}")
            return errors
    if "const" in schema and value != schema["const"]:
        err(f"must equal {schema['const']!r}")
    if isinstance(schema.get("enum"), list) and value not in schema["enum"]:
        err(f"{value!r} is not one of {schema['enum'][:8]}")
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            matches = sum(1 for s in schema[key] if not validate_schema(value, s, path, []))
            if matches == 0:
                err(f"matches no {key} branch")
            elif key == "oneOf" and matches > 1:
                err("matches more than one oneOf branch")
    if isinstance(schema.get("allOf"), list):
        for s in schema["allOf"]:
            validate_schema(value, s, path, errors)

    if isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for name in schema.get("required") or []:
            if name not in value:
                err(f"missing required property {name!r}")
        for name, sub in props.items():
            if name in value:
                validate_schema(value[name], sub, f"{path}.{name}", errors)
        extra = schema.get("additionalProperties", True)
        if extra is False:
            for name in value:
                if name not in props:
                    err(f"unexpected property {name!r}")
        elif isinstance(extra, dict):
            for name, v in value.items():
                if name not in props:
                    validate_schema(v, extra, f"{path}.{name}", errors)
        if isinstance(schema.get("minProperties"), int) and len(value) < schema["minProperties"]:
            err(f"fewer than {schema['minProperties']} properties")
        if isinstance(schema.get("maxProperties"), int) and len(value) > schema["maxProperties"]:
            err(f"more than {schema['maxProperties']} properties")
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, v in enumerate(value[:MAX_ARRAY_ITEMS]):
                validate_schema(v, items, f"{path}[{i}]", errors)
        if isinstance(schema.get("minItems"), int) and len(value) < schema["minItems"]:
            err(f"fewer than {schema['minItems']} items")
        if isinstance(schema.get("maxItems"), int) and len(value) > schema["maxItems"]:
            err(f"more than {schema['maxItems']} items")
        if schema.get("uniqueItems") is True:
            seen = [json.dumps(v, sort_keys=True) for v in value]
            if len(set(seen)) != len(seen):
                err("items are not unique")
    if isinstance(value, str):
        if isinstance(schema.get("minLength"), int) and len(value) < schema["minLength"]:
            err(f"shorter than {schema['minLength']}")
        if isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"]:
            err(f"longer than {schema['maxLength']}")
        if isinstance(schema.get("pattern"), str):
            try:
                if re.search(schema["pattern"], value) is None:
                    err(f"does not match {schema['pattern']!r}")
            except re.error:
                pass  # an invalid regex is ignored, as a permissive validator does
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, ok in (
            ("minimum", lambda v, b: v >= b),
            ("maximum", lambda v, b: v <= b),
            ("exclusiveMinimum", lambda v, b: v > b),
            ("exclusiveMaximum", lambda v, b: v < b),
        ):
            if isinstance(schema.get(key), (int, float)) and not ok(value, schema[key]):
                err(f"violates {key} {schema[key]}")
        if isinstance(schema.get("multipleOf"), (int, float)) and schema["multipleOf"]:
            q = value / schema["multipleOf"]
            if abs(q - round(q)) > 1e-9:
                err(f"not a multiple of {schema['multipleOf']}")
    return errors
