"""Minimal base class (`GameAdapter`) for building GameJack v0.4 games with zero boilerplate.

Handles:
- Seat allocation & `is_full`
- Per-seat `frame_id` tracking & reconnect snapshots (`increment_frame=False`)
- Strict `frame_id` matching (`stale_frame` / `invalid_params`)
- Turn gating (`not_your_turn`) & action legality (`illegal_action`)
- Full `params` schema validation (`int` rejecting `bool`, `float`, `string`, `bool`, `enum`,
  `int[]`, `string[]`, `object`, `optional`, `min`/`max`/`values`, array constraints)
- Safe default `world.status` / `world.active_seat` / `world.opponents` projection
"""

from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "0.4"

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _ensure_repo_root() -> None:
    root_str = str(_REPO_ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strict_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_param_value(name: str, spec: dict[str, Any], value: Any) -> str | None:
    """Validate a single parameter value against a GameJack param schema.

    Returns an error detail string when invalid, or None when valid.
    """
    ptype = str(spec.get("type", "string"))

    if ptype == "int":
        if not _is_strict_int(value):
            return f"Parameter '{name}' must be an integer."
        if "min" in spec and value < spec["min"]:
            return f"Parameter '{name}' must be >= {spec['min']}, got {value}."
        if "max" in spec and value > spec["max"]:
            return f"Parameter '{name}' must be <= {spec['max']}, got {value}."
        return None

    if ptype == "float":
        if not _is_strict_number(value):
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
            return f"Parameter '{name}' value {value!r} is not in allowed enum values {values!r}."
        return None

    if ptype == "int[]":
        if not isinstance(value, list):
            return f"Parameter '{name}' must be an array of integers."
        err = _validate_array_bounds(name, spec, value)
        if err is not None:
            return err
        for idx, item in enumerate(value):
            if not _is_strict_int(item):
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
        sub_schema = spec.get("fields") or spec.get("properties") or {}
        if isinstance(sub_schema, dict):
            return validate_params(sub_schema, value, prefix=f"{name}.")
        return None

    return None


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


def validate_params(schema: dict[str, Any], provided: Any, *, prefix: str = "") -> str | None:
    """Validate a `params` dict against an action's parameter schema."""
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


def _normalize_events(
    result: str | list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None,
    seat_ids: list[str],
    *,
    default_urgency: str = "normal",
) -> dict[str, list[dict[str, Any]]]:
    """Convert hook return values (`str`, `list[event]`, or `dict[seat_id, list[event]]`) to per-seat lists."""
    per_seat: dict[str, list[dict[str, Any]]] = {sid: [] for sid in seat_ids}
    if result is None:
        return per_seat
    if isinstance(result, str):
        ev = {"urgency": default_urgency, "trust": "system", "text": result}
        return {sid: [dict(ev)] for sid in seat_ids}
    if isinstance(result, list):
        return {sid: copy.deepcopy(result) for sid in seat_ids}
    if isinstance(result, dict):
        for sid, evs in result.items():
            if sid in per_seat and isinstance(evs, list):
                per_seat[sid] = copy.deepcopy(evs)
        return per_seat
    raise TypeError(f"Unsupported event return type from GameAdapter hook: {type(result).__name__}")


class GameAdapter:
    """Batteries-included base class for GameJack v0.4 game adapters.

    Subclasses typically only define `rules_summary`, `max_players`, and implement:
    - `get_state(seat_id)` -> `(self_private, self_public, world)`
    - `get_actions(seat_id)` -> `list[action_spec]`
    - `on_action(seat_id, action, params)` -> `str | list[event] | dict[seat_id, list[event]] | None`
    """

    protocol_version: str = PROTOCOL_VERSION
    max_players: int = 1
    rules_summary: str = ""

    def __init__(self) -> None:
        self.status: str = "waiting"
        self.players: dict[str, dict[str, Any]] = {}
        self.active_seat: str | None = None
        self.winner: str | None = None
        self._frame_ids: dict[str, int] = {}
        self._last_actions: dict[str, list[dict[str, Any]]] = {}

    @property
    def is_full(self) -> bool:
        return len(self.players) >= self.max_players

    def add_player(self, name: str) -> str:
        seat_id = f"player_{len(self.players) + 1}"
        self.players[seat_id] = {"name": name}
        self._frame_ids[seat_id] = 0
        self._last_actions[seat_id] = []
        return seat_id

    def finish(self, winner: str | None = None) -> None:
        """Mark the match finished and clear `active_seat`."""
        self.status = "finished"
        self.active_seat = None
        self.winner = winner

    # ------------------------------------------------------------------ hooks

    def on_start(self) -> str | list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None:
        """Called once when the room fills. Defaults to giving the turn to `player_1`."""
        self.active_seat = "player_1"
        return None

    def get_state(self, seat_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Return `(self_private, self_public, world)` sanitized for `seat_id`."""
        raise NotImplementedError("Subclasses must implement get_state(seat_id).")

    def get_actions(self, seat_id: str) -> list[dict[str, Any]]:
        """Return legal `available_actions` for `seat_id` while it may act."""
        raise NotImplementedError("Subclasses must implement get_actions(seat_id).")

    def on_action(
        self,
        seat_id: str,
        action: str,
        params: dict[str, Any],
    ) -> str | list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None:
        """Apply a validated action and return optional event text/list/per-seat dict."""
        raise NotImplementedError("Subclasses must implement on_action(seat_id, action, params).")

    def get_public_world(self) -> dict[str, Any]:
        """Optional public-only world projection for `spectator_view='public'`."""
        if not self.players:
            return {"status": self.status, "active_seat": self.active_seat, "opponents": []}
        first_seat = next(iter(self.players))
        _, _, world = self.get_state(first_seat)
        return copy.deepcopy(world)

    # --------------------------------------------------------- server contract

    def start_game(self) -> dict[str, dict[str, Any]]:
        self.status = "playing"
        raw_events = self.on_start()
        per_seat = _normalize_events(raw_events, list(self.players.keys()), default_urgency="interrupt")
        return {sid: self.build_frame(sid, per_seat[sid], increment_frame=True) for sid in self.players}

    def build_frame(
        self,
        seat_id: str,
        events: list[dict[str, Any]],
        increment_frame: bool = True,
    ) -> dict[str, Any]:
        if increment_frame:
            self._frame_ids[seat_id] = self._frame_ids.get(seat_id, 0) + 1

        self_private, self_public, world_in = self.get_state(seat_id)
        world = copy.deepcopy(world_in) if isinstance(world_in, dict) else {}
        world.setdefault("status", self.status)
        world.setdefault("active_seat", self.active_seat)
        if "opponents" not in world:
            world["opponents"] = [
                {"id": oid, "name": info["name"]}
                for oid, info in self.players.items()
                if oid != seat_id
            ]

        may_act = self.status == "playing" and (self.active_seat is None or self.active_seat == seat_id)
        actions = copy.deepcopy(self.get_actions(seat_id)) if may_act else []
        self._last_actions[seat_id] = actions

        return {
            "type": "semantic_frame",
            "protocol": self.protocol_version,
            "frame_id": self._frame_ids.get(seat_id, 0),
            "self": {
                "id": seat_id,
                "private": copy.deepcopy(self_private) if isinstance(self_private, dict) else {},
                "public": copy.deepcopy(self_public) if isinstance(self_public, dict) else {},
            },
            "world": world,
            "events": copy.deepcopy(events),
            "available_actions": actions,
        }

    def build_snapshot_frame(self, seat_id: str) -> dict[str, Any]:
        """Reconnect snapshot — preserves current `frame_id`."""
        return self.build_frame(
            seat_id,
            [{"urgency": "normal", "trust": "system", "text": "重连快照"}],
            increment_frame=False,
        )

    def build_spectator_frame(self, view: str = "public") -> dict[str, Any]:
        """Read-only spectator projection with empty `self.private` and `available_actions`."""
        world = self.get_public_world()
        world.setdefault("status", self.status)
        world.setdefault("active_seat", self.active_seat)
        return {
            "type": "semantic_frame",
            "protocol": self.protocol_version,
            "frame_id": max(self._frame_ids.values(), default=0),
            "spectator": True,
            "spectator_view": "public" if view != "omniscient" else view,
            "self": {"id": "spectator", "private": {}, "public": {}},
            "world": world,
            "events": [],
            "available_actions": [],
        }

    def apply_action_v2(
        self,
        seat_id: str,
        frame_id: Any,
        action: Any,
        params: Any,
    ) -> tuple[bool, str | None, str, dict[str, dict[str, Any]]]:
        if seat_id not in self.players:
            return False, "seat_invalid", f"Unknown seat: {seat_id!r}", {}
        if self.status != "playing" or (self.active_seat is not None and self.active_seat != seat_id):
            return False, "not_your_turn", "Not your turn.", {}
        if not _is_strict_int(frame_id):
            return False, "invalid_params", "Field 'frame_id' must be an integer.", {}
        expected_fid = self._frame_ids.get(seat_id, 0)
        if frame_id != expected_fid:
            return False, "stale_frame", f"Expected frame_id {expected_fid}, got {frame_id}.", {}
        if not isinstance(action, str) or not action:
            return False, "invalid_params", "Field 'action' must be a non-empty string.", {}

        legal = self._last_actions.get(seat_id, [])
        action_spec = next((a for a in legal if a.get("action") == action), None)
        if action_spec is None:
            return False, "illegal_action", f"Action '{action}' is not available in frame {expected_fid}.", {}

        schema = action_spec.get("params") or {}
        if not isinstance(schema, dict):
            schema = {}
        err = validate_params(schema, params)
        if err is not None:
            return False, "invalid_params", err, {}

        raw_events = self.on_action(seat_id, action, params)
        per_seat = _normalize_events(raw_events, list(self.players.keys()))
        frames = {sid: self.build_frame(sid, per_seat[sid], increment_frame=True) for sid in self.players}
        return True, None, "", frames


def create_server(
    game_cls: type[GameAdapter],
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    error_recovery: str | None = "legal_list",
    **server_kwargs: Any,
) -> Any:
    """Instantiate a `GameJackServer` configured for a `GameAdapter` subclass."""
    _ensure_repo_root()
    from server import GameJackServer

    return GameJackServer(
        host=host,
        port=port,
        game_factory=game_cls,
        protocol_version=getattr(game_cls, "protocol_version", PROTOCOL_VERSION),
        error_recovery=error_recovery,
        **server_kwargs,
    )


def serve(
    game_cls: type[GameAdapter],
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    error_recovery: str | None = "legal_list",
    **server_kwargs: Any,
) -> None:
    """Blocking convenience entry point to run a `GameAdapter` subclass locally."""
    async def _run() -> None:
        srv = create_server(
            game_cls,
            host=host,
            port=port,
            error_recovery=error_recovery,
            **server_kwargs,
        )
        await srv.start()
        try:
            await asyncio.Future()
        finally:
            await srv.stop()

    asyncio.run(_run())
