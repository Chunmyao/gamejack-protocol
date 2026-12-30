"""GameJack (GJ) v1.0 wire protocol constants, defaults, and parameter validation."""

from __future__ import annotations

import copy
from typing import Any

PROTOCOL_VERSION = "1.0"
PROTOCOL_MAJOR = 1

ALLOWED_ROLES = frozenset({"player", "spectator"})
ALLOWED_VIEWS = frozenset({"public", "seat", "omniscient"})
ALLOWED_URGENCIES = frozenset({"interrupt", "normal", "background"})
ALLOWED_TRUST = frozenset({"system", "player_speech"})
ALLOWED_ERROR_CODES = frozenset(
    {"stale_frame", "illegal_action", "invalid_params", "not_your_turn", "seat_invalid"}
)
ALLOWED_ERROR_RECOVERY = frozenset({"legal_list", "stop", "silent"})
ALLOWED_OUTCOMES = frozenset({"applied", "blocked", "no_effect", "transitioning"})
FORBIDDEN_KEY_PREFIXES = ("omniscient_", "debug_", "_internal_")


def parse_major(version: Any) -> int | None:
    """Return integer major version for 'major.minor' strings, else None."""
    if not isinstance(version, str):
        return None
    parts = version.split(".")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    return int(parts[0])


def is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_strict_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_array_bounds(name: str, spec: dict[str, Any], value: list[Any]) -> str | None:
    if "min_items" in spec and len(value) < spec["min_items"]:
        return f"Parameter '{name}' requires at least {spec['min_items']} item(s)."
    if "max_items" in spec and len(value) > spec["max_items"]:
        return f"Parameter '{name}' allows at most {spec['max_items']} item(s)."
    if spec.get("unique_items"):
        seen: list[Any] = []
        for item in value:
            if any(type(item) is type(s) and item == s for s in seen):
                return f"Parameter '{name}' items must be unique."
            seen.append(item)
    return None


def validate_param_value(name: str, spec: dict[str, Any], value: Any) -> str | None:
    """Validate one value against a GJ v1.0 param spec. Returns error message or None."""
    ptype = str(spec.get("type", "string"))

    if ptype == "int":
        if not is_strict_int(value):
            return f"Parameter '{name}' must be an integer."
        if "min" in spec and value < spec["min"]:
            return f"Parameter '{name}' must be >= {spec['min']}, got {value}."
        if "max" in spec and value > spec["max"]:
            return f"Parameter '{name}' must be <= {spec['max']}, got {value}."
        return None

    if ptype == "float":
        if not is_strict_number(value):
            return f"Parameter '{name}' must be a number."
        if "min" in spec and value < spec["min"]:
            return f"Parameter '{name}' must be >= {spec['min']}, got {value}."
        if "max" in spec and value > spec["max"]:
            return f"Parameter '{name}' must be <= {spec['max']}, got {value}."
        return None

    if ptype == "bool":
        if not isinstance(value, bool):
            return f"Parameter '{name}' must be a boolean."
        return None

    if ptype == "string":
        if not isinstance(value, str):
            return f"Parameter '{name}' must be a string."
        return None

    if ptype == "enum":
        values = spec.get("values")
        if not isinstance(values, list) or not values:
            return f"Parameter '{name}' enum schema is missing values."
        if not any(type(value) is type(allowed) and value == allowed for allowed in values):
            return f"Parameter '{name}' value {value!r} is not in {values!r}."
        return None

    if ptype == "int[]":
        if not isinstance(value, list):
            return f"Parameter '{name}' must be an array of integers."
        err = _validate_array_bounds(name, spec, value)
        if err is not None:
            return err
        for idx, item in enumerate(value):
            if not is_strict_int(item):
                return f"Parameter '{name}[{idx}]' must be an integer."
            if "item_min" in spec and item < spec["item_min"]:
                return f"Parameter '{name}[{idx}]' must be >= {spec['item_min']}, got {item}."
            if "item_max" in spec and item > spec["item_max"]:
                return f"Parameter '{name}[{idx}]' must be <= {spec['item_max']}, got {item}."
        return None

    if ptype == "string[]":
        if not isinstance(value, list):
            return f"Parameter '{name}' must be an array of strings."
        err = _validate_array_bounds(name, spec, value)
        if err is not None:
            return err
        allowed = spec.get("values")
        for idx, item in enumerate(value):
            if not isinstance(item, str):
                return f"Parameter '{name}[{idx}]' must be a string."
            if isinstance(allowed, list) and item not in allowed:
                return f"Parameter '{name}[{idx}]' value {item!r} is not in {allowed!r}."
        return None

    if ptype == "object":
        if not isinstance(value, dict):
            return f"Parameter '{name}' must be an object."
        if "fields" in spec and "properties" not in spec:
            return f"Parameter '{name}' uses deprecated 'fields'; v1.0 requires 'properties'."
        sub_schema = spec.get("properties") or {}
        if isinstance(sub_schema, dict):
            return validate_params(sub_schema, value, prefix=f"{name}.")
        return None

    return None


def validate_params(schema: dict[str, Any], provided: Any, *, prefix: str = "") -> str | None:
    """Validate an action's params dict against its GJ v1.0 parameter schema."""
    if provided is None:
        provided = {}
    if not isinstance(provided, dict):
        return "Field 'params' must be a JSON object."

    for pname, raw_spec in schema.items():
        if not isinstance(raw_spec, dict):
            continue
        optional = bool(raw_spec.get("optional", False))
        if pname not in provided or provided[pname] is None:
            if not optional:
                return f"Missing required parameter '{prefix}{pname}'."
            continue
        err = validate_param_value(f"{prefix}{pname}", raw_spec, provided[pname])
        if err is not None:
            return err

    for pname in provided:
        if pname not in schema:
            return f"Unexpected parameter '{prefix}{pname}'."

    return None


def normalize_frame(frame: dict[str, Any], *, default_seat: str | None = None) -> dict[str, Any]:
    """Return a copy of a v1.0 frame with sparse defaults materialized."""
    out = copy.deepcopy(frame)
    out.setdefault("phase", "playing")
    self_obj = out.get("self")
    if not isinstance(self_obj, dict):
        self_obj = {}
    if default_seat and "seat" not in self_obj:
        self_obj["seat"] = default_seat
    self_obj.setdefault("private", {})
    self_obj.setdefault("public", {})
    out["self"] = self_obj

    events = out.get("events")
    if not isinstance(events, list):
        events = []
    norm_events = []
    for ev in events:
        if isinstance(ev, dict):
            nev = dict(ev)
            nev.setdefault("urgency", "normal")
            nev.setdefault("trust", "system")
            norm_events.append(nev)
    out["events"] = norm_events

    actions = out.get("actions")
    if not isinstance(actions, list):
        actions = []
    norm_actions = []
    for act in actions:
        if isinstance(act, dict):
            nact = dict(act)
            nact.setdefault("params", {})
            nact.setdefault("destructive", False)
            norm_actions.append(nact)
    out["actions"] = norm_actions
    return out
