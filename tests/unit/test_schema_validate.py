"""The schema validator, one test per supported keyword (legacy lines ~160-269)."""

from basalt_worker.core.schema_validate import json_type_ok, validate_schema


def test_json_type_ok_per_type() -> None:
    assert json_type_ok({}, "object") and not json_type_ok([], "object")
    assert json_type_ok([], "array") and not json_type_ok({}, "array")
    assert json_type_ok("x", "string") and not json_type_ok(1, "string")
    assert json_type_ok(3, "integer") and not json_type_ok(3.5, "integer")
    assert json_type_ok(3.5, "number") and not json_type_ok("3", "number")
    assert json_type_ok(True, "boolean") and not json_type_ok(1, "boolean")
    assert json_type_ok(None, "null") and not json_type_ok(0, "null")
    assert json_type_ok(callable, "unknown-type")  # unknown type names pass


def test_booleans_are_never_numbers_or_integers() -> None:
    assert validate_schema(True, {"type": "integer"}) == ["$: expected integer, got bool"]
    assert validate_schema(True, {"type": "number"}) == ["$: expected number, got bool"]
    assert validate_schema(True, {"type": ["integer", "string"]}) == ["$: expected integer/string, got bool"]
    assert validate_schema(True, {"type": "boolean"}) == []
    assert validate_schema(True, {"type": ["integer", "boolean"]}) == []


def test_type_string_and_list() -> None:
    assert validate_schema({"a": 1}, {"type": "object"}) == []
    assert validate_schema([1], {"type": "array"}) == []
    assert validate_schema("s", {"type": ["string", "null"]}) == []
    assert validate_schema(None, {"type": ["string", "null"]}) == []
    assert validate_schema(1, {"type": "string"}) == ["$: expected string, got int"]


def test_const() -> None:
    assert validate_schema("ok", {"const": "ok"}) == []
    assert validate_schema(3, {"const": 3}) == []
    assert validate_schema("no", {"const": "ok"}) == ["$: must equal 'ok'"]


def test_enum() -> None:
    assert validate_schema("b", {"enum": ["a", "b", "c"]}) == []
    assert validate_schema("z", {"enum": ["a", "b", "c"]}) == ["$: 'z' is not one of ['a', 'b', 'c']"]
    assert validate_schema(9, {"enum": [1, 2]}) == ["$: 9 is not one of [1, 2]"]


def test_any_of() -> None:
    schema = {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    assert validate_schema("s", schema) == []
    assert validate_schema(5, schema) == []
    assert validate_schema([], schema) == ["$: matches no anyOf branch"]


def test_one_of_zero_and_multiple_matches() -> None:
    zero = {"oneOf": [{"type": "string"}, {"type": "integer"}]}
    assert validate_schema([], zero) == ["$: matches no oneOf branch"]
    multi = {"oneOf": [{"type": "number"}, {"type": "integer", "minimum": 0}]}
    assert validate_schema(5, multi) == ["$: matches more than one oneOf branch"]
    single = {"oneOf": [{"type": "number"}, {"type": "integer", "minimum": 10}]}
    assert validate_schema(5, single) == []


def test_all_of() -> None:
    schema = {"allOf": [{"type": "object"}, {"properties": {"a": {"type": "integer"}}}]}
    assert validate_schema({"a": 1}, schema) == []
    assert validate_schema({"a": "x"}, schema) == ["$.a: expected integer, got str"]
    assert validate_schema(1, schema) == ["$: expected object, got int"]


def test_object_properties_and_required() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}}
    assert validate_schema({"a": 1, "b": "s"}, schema) == []
    assert validate_schema({"a": "x"}, schema) == ["$.a: expected integer, got str"]
    assert validate_schema({}, {"required": ["a"]}) == ["$: missing required property 'a'"]
    assert validate_schema({"b": 2}, {"properties": {"a": {"type": "integer"}}, "required": ["a"]}) == [
        "$: missing required property 'a'"
    ]


def test_additional_properties_false_and_schema() -> None:
    schema = {"properties": {"a": {}}, "additionalProperties": False}
    assert validate_schema({"a": 1}, schema) == []
    assert validate_schema({"a": 1, "b": 2}, schema) == ["$: unexpected property 'b'"]
    extra = {"properties": {"a": {}}, "additionalProperties": {"type": "integer"}}
    assert validate_schema({"a": 1, "b": 2}, extra) == []
    assert validate_schema({"a": 1, "b": "x"}, extra) == ["$.b: expected integer, got str"]


def test_min_max_properties() -> None:
    assert validate_schema({"a": 1}, {"minProperties": 2}) == ["$: fewer than 2 properties"]
    assert validate_schema({"a": 1, "b": 2}, {"minProperties": 2}) == []
    assert validate_schema({"a": 1, "b": 2}, {"maxProperties": 1}) == ["$: more than 1 properties"]
    assert validate_schema({"a": 1}, {"maxProperties": 1}) == []


def test_array_items_with_paths() -> None:
    schema = {"items": {"type": "integer"}}
    assert validate_schema([1, 2], schema) == []
    assert validate_schema([1, "x", 3], schema) == ["$[1]: expected integer, got str"]


def test_array_items_beyond_64_are_unchecked() -> None:
    value = [1] * 64 + ["bad"]
    assert validate_schema(value, {"items": {"type": "integer"}}) == []
    assert validate_schema(["bad"], {"items": {"type": "integer"}}) == ["$[0]: expected integer, got str"]


def test_min_max_items() -> None:
    assert validate_schema([1], {"minItems": 2}) == ["$: fewer than 2 items"]
    assert validate_schema([1, 2], {"minItems": 2}) == []
    assert validate_schema([1, 2], {"maxItems": 1}) == ["$: more than 1 items"]
    assert validate_schema([1], {"maxItems": 1}) == []


def test_unique_items() -> None:
    assert validate_schema([1, 2], {"uniqueItems": True}) == []
    assert validate_schema([1, 1], {"uniqueItems": True}) == ["$: items are not unique"]
    assert validate_schema([{"a": 1, "b": 2}, {"b": 2, "a": 1}], {"uniqueItems": True}) == [
        "$: items are not unique"
    ]  # key order does not matter
    assert validate_schema([1, 1], {"uniqueItems": False}) == []


def test_string_length_and_pattern() -> None:
    assert validate_schema("ab", {"minLength": 3}) == ["$: shorter than 3"]
    assert validate_schema("abc", {"minLength": 3}) == []
    assert validate_schema("abcd", {"maxLength": 3}) == ["$: longer than 3"]
    assert validate_schema("abc", {"maxLength": 3}) == []
    assert validate_schema("abc1", {"pattern": r"\d"}) == []
    assert validate_schema("abc", {"pattern": r"\d"}) == [r"$: does not match '\\d'"]
    assert validate_schema("abc", {"pattern": "^b"}) == ["$: does not match '^b'"]


def test_invalid_pattern_is_ignored() -> None:
    assert validate_schema("abc", {"pattern": "["}) == []


def test_number_bounds() -> None:
    assert validate_schema(1, {"minimum": 1}) == []
    assert validate_schema(0.5, {"minimum": 1}) == ["$: violates minimum 1"]
    assert validate_schema(1, {"maximum": 1}) == []
    assert validate_schema(1.5, {"maximum": 1}) == ["$: violates maximum 1"]
    assert validate_schema(2, {"exclusiveMinimum": 1}) == []
    assert validate_schema(1, {"exclusiveMinimum": 1}) == ["$: violates exclusiveMinimum 1"]
    assert validate_schema(1, {"exclusiveMaximum": 2}) == []
    assert validate_schema(2, {"exclusiveMaximum": 2}) == ["$: violates exclusiveMaximum 2"]


def test_multiple_of() -> None:
    assert validate_schema(6, {"multipleOf": 3}) == []
    assert validate_schema(7, {"multipleOf": 3}) == ["$: not a multiple of 3"]
    assert validate_schema(0.3, {"multipleOf": 0.1}) == []  # float noise within tolerance
    assert validate_schema(5, {"multipleOf": 0}) == []  # a zero divisor is skipped


def test_unknown_keywords_are_ignored() -> None:
    schema = {"type": "string", "format": "date-time", "title": "X", "examples": ["a"]}
    assert validate_schema("any", schema) == []


def test_non_dict_schema_returns_errors_unchanged() -> None:
    errors = ["$: pre-existing"]
    assert validate_schema(1, None, errors=errors) is errors
    assert validate_schema(1, "not a schema", errors=errors) is errors
    assert errors == ["$: pre-existing"]
    assert validate_schema(1, {"type": "string"}) == ["$: expected string, got int"]


def test_error_cap_of_five() -> None:
    schema = {"required": [f"p{i}" for i in range(10)]}
    assert validate_schema({}, schema) == [
        "$: missing required property 'p0'",
        "$: missing required property 'p1'",
        "$: missing required property 'p2'",
        "$: missing required property 'p3'",
        "$: missing required property 'p4'",
    ]


def test_nested_errors_stop_at_cap_across_levels() -> None:
    schema = {"type": "object", "required": ["a", "b", "c", "d", "e", "f"], "properties": {"a": {"type": "integer"}}}
    assert len(validate_schema({"a": "x"}, schema)) == 5


def test_default_and_explicit_path() -> None:
    assert validate_schema(1, {"type": "string"}, "response")[0].startswith("response:")
    assert validate_schema(1, {"type": "string"})[0].startswith("$:")
