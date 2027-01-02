"""GameJack v2 restricted JSON Schema parameter validator (Spec section 6.3).

Enforces:
- Top-level params schema must be {"type": "object", ...}
- Only spec-allowed keywords are accepted when registering action_defs
- `additionalProperties` defaults to `false` recursively across all nested object schemas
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


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _is_integer(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def validate_params_schema_def(schema: Any, path: str = "params") -> None:
    """Validate that an action_defs `params` schema conforms to Spec 6.3."""
    if not isinstance(schema, dict):
        raise ValueError(f"{path} schema must be an object")

    unknown = set(schema.keys()) - ALLOWED_SCHEMA_KEYWORDS
    if unknown:
        raise ValueError(f"{path} uses disallowed schema keywords: {sorted(unknown)}")

    if path == "params" and schema.get("type") != "object":
        raise ValueError("Top-level params schema must have type='object'")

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
    """Validate `value` against a restricted v2 params schema.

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
        if value != schema["const"] or type(value) is not type(schema["const"]):
            return False, path, f"must equal {schema['const']!r}"

    if "enum" in schema:
        matched = any(value == item and (type(value) is bool) == (type(item) is bool) for item in schema["enum"])
        if not matched:
            return False, path, f"must be one of {schema['enum']!r}"

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            return False, path, f"length must be >= {schema['minLength']}"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return False, path, f"length must be <= {schema['maxLength']}"
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            return False, path, f"must match pattern {schema['pattern']!r}"

    if _is_number(value):
        num = float(value)
        if "minimum" in schema and num < schema["minimum"]:
            return False, path, f"must be >= {schema['minimum']}"
        if "maximum" in schema and num > schema["maximum"]:
            return False, path, f"must be <= {schema['maximum']}"
        if "exclusiveMinimum" in schema and num <= schema["exclusiveMinimum"]:
            return False, path, f"must be > {schema['exclusiveMinimum']}"
        if "exclusiveMaximum" in schema and num >= schema["exclusiveMaximum"]:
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
