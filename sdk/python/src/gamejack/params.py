"""GameJack restricted JSON Schema parameter validator (Spec section 6.3).

Enforces:
- Top-level params schema must be {"type": "object", ...}
- Only spec-allowed keywords are accepted when registering action_defs
- Validates structural types of schema keywords themselves (`required`, `enum`, bounds, `type`)
- `additionalProperties` defaults to `false` recursively across all nested object schemas
- JSON-consistent equality for `const` and `enum` (1 == 1.0, bool distinct from int/float)
- Returns a precise `param_path` (e.g. "params.direction" or "params") on failure
"""

from __future__ import annotations

import math
import re
from typing import Any

ALLOWED_SCHEMA_KEYWORDS: frozenset[str] = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "enum",
        "const",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "pattern",
        "items",
        "minItems",
        "maxItems",
        "description",
        "default",
        "examples",
    }
)

_VALID_JSON_TYPES: frozenset[str] = frozenset(
    {"object", "array", "string", "boolean", "integer", "number", "null"}
)


def _is_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return abs(val) <= 10**308
    if isinstance(val, float):
        return math.isfinite(val)
    return False


def _is_integer(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and abs(val) <= 10**308


def _json_equal(a: Any, b: Any) -> bool:
    """Compare two decoded JSON values per JSON Schema equality semantics."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if _is_number(a) and _is_number(b):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def validate_params_schema_def(schema: Any, path: str = "params") -> None:
    """Validate that an action_defs `params` schema conforms to Spec 6.3."""
    if not isinstance(schema, dict):
        raise ValueError(f"{path} schema must be an object")

    unknown = set(schema.keys()) - ALLOWED_SCHEMA_KEYWORDS
    if unknown:
        raise ValueError(f"{path} uses disallowed schema keywords: {sorted(unknown)}")

    if "type" in schema:
        stype = schema["type"]
        if isinstance(stype, str):
            if stype not in _VALID_JSON_TYPES:
                raise ValueError(f"{path}.type invalid JSON type: {stype!r}")
        elif isinstance(stype, list):
            if not stype or not all(isinstance(t, str) and t in _VALID_JSON_TYPES for t in stype):
                raise ValueError(f"{path}.type list must be non-empty array of valid JSON type strings")
        else:
            raise ValueError(f"{path}.type must be a string or list of strings")

    if path == "params" and schema.get("type") != "object":
        raise ValueError("Top-level params schema must have type='object'")

    if "required" in schema:
        req = schema["required"]
        if not isinstance(req, list) or not all(isinstance(item, str) and item for item in req):
            raise ValueError(f"{path}.required must be an array of non-empty strings")
        if len(set(req)) != len(req):
            raise ValueError(f"{path}.required must not contain duplicate property names")

    if "enum" in schema:
        enum_vals = schema["enum"]
        if not isinstance(enum_vals, list) or len(enum_vals) == 0:
            raise ValueError(f"{path}.enum must be a non-empty array")

    for int_bound in ("minLength", "maxLength", "minItems", "maxItems"):
        if int_bound in schema:
            val = schema[int_bound]
            if not _is_integer(val) or val < 0:
                raise ValueError(f"{path}.{int_bound} must be a non-negative integer")

    for num_bound in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if num_bound in schema and not _is_number(schema[num_bound]):
            raise ValueError(f"{path}.{num_bound} must be a finite number")

    if "description" in schema and not isinstance(schema["description"], str):
        raise ValueError(f"{path}.description must be a string")

    if "examples" in schema and not isinstance(schema["examples"], list):
        raise ValueError(f"{path}.examples must be an array")

    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            raise ValueError(f"{path}.properties must be an object")
        for key, sub in props.items():
            validate_params_schema_def(sub, f"{path}.properties.{key}")

    if "items" in schema:
        validate_params_schema_def(schema["items"], f"{path}.items")

    if "additionalProperties" in schema:
        ap = schema["additionalProperties"]
        if isinstance(ap, dict):
            validate_params_schema_def(ap, f"{path}.additionalProperties")
        elif not isinstance(ap, bool):
            raise ValueError(f"{path}.additionalProperties must be a boolean or schema object")

    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            raise ValueError(f"{path}.pattern must be a string")
        re.compile(schema["pattern"])


def _check_type(expected: str, value: Any) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return _is_integer(value)
    if expected == "number":
        return _is_number(value)
    if expected == "null":
        return value is None
    return False


def validate_params_value(
    schema: dict[str, Any],
    value: Any,
    path: str = "params",
) -> tuple[bool, str | None, str | None]:
    """Validate `value` against a restricted params schema.

    Returns (ok, param_path, message).
    """
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _check_type(expected_type, value):
            return False, path, f"expected {expected_type}"
    elif isinstance(expected_type, list):
        if not any(_check_type(t, value) for t in expected_type):
            return False, path, f"expected one of {expected_type}"

    if "const" in schema:
        if not _json_equal(value, schema["const"]):
            return False, path, f"must equal {schema['const']!r}"

    if "enum" in schema:
        if not any(_json_equal(value, item) for item in schema["enum"]):
            return False, path, f"must be one of {schema['enum']!r}"

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            return False, path, f"length must be >= {schema['minLength']}"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return False, path, f"length must be <= {schema['maxLength']}"
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            return False, path, f"must match pattern {schema['pattern']!r}"

    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            return False, path, f"must be >= {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return False, path, f"must be <= {schema['maximum']}"
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            return False, path, f"must be > {schema['exclusiveMinimum']}"
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            return False, path, f"must be < {schema['exclusiveMaximum']}"

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            return False, path, f"must have at least {schema['minItems']} items"
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return False, path, f"must have at most {schema['maxItems']} items"
        if "items" in schema and isinstance(schema["items"], dict):
            for idx, item in enumerate(value):
                ok, err_path, msg = validate_params_value(schema["items"], item, f"{path}[{idx}]")
                if not ok:
                    return False, err_path, msg

    if isinstance(value, dict):
        props: dict[str, Any] = schema.get("properties", {})
        required: list[str] = schema.get("required", [])
        for req_key in required:
            if req_key not in value:
                return False, f"{path}.{req_key}", f"missing required property {req_key!r}"

        # Spec 6.3: additionalProperties defaults to False at every object level.
        additional = schema.get("additionalProperties", False)
        for key, prop_val in value.items():
            sub_path = f"{path}.{key}"
            if key in props:
                ok, err_path, msg = validate_params_value(props[key], prop_val, sub_path)
                if not ok:
                    return False, err_path, msg
            elif additional is False:
                return False, sub_path, f"unexpected property {key!r}"
            elif isinstance(additional, dict):
                ok, err_path, msg = validate_params_value(additional, prop_val, sub_path)
                if not ok:
                    return False, err_path, msg

    return True, None, None
