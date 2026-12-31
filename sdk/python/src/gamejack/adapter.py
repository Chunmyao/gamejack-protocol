"""Minimal base class (`GameAdapter`) for building GameJack v1.0 games."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from gamejack.protocol import PROTOCOL_VERSION, is_strict_int, validate_params


def _normalize_events(
    result: str | list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None,
    seat_ids: list[str],
    *,
    default_urgency: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Convert hook return values (`str`, `list[event]`, or `dict[seat, list[event]]`) to per-seat lists."""
    per_seat: dict[str, list[dict[str, Any]]] = {sid: [] for sid in seat_ids}
    if result is None:
        return per_seat
    if isinstance(result, str):
        ev: dict[str, Any] = {"text": result}
        if default_urgency and default_urgency != "normal":
            ev["urgency"] = default_urgency
        return {sid: [dict(ev)] for sid in seat_ids}
    if isinstance(result, list):
        return {sid: copy.deepcopy(result) for sid in seat_ids}
    if isinstance(result, dict):
        for sid, evs in result.items():
            if sid in per_seat and isinstance(evs, list):
                per_seat[sid] = copy.deepcopy(evs)
        return per_seat
    raise TypeError(f"Unsupported event return type from GameAdapter hook: {type(result).__name__}")


def _compact_action_spec(spec: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(spec)
    if out.get("params") == {}:
        out.pop("params", None)
    if out.get("destructive") is False:
        out.pop("destructive", None)
    if out.get("sync") == "strict":
        out.pop("sync", None)
    return out


class GameAdapter:
    """Batteries-included base class for GameJack v1.0 game adapters.

    Subclasses typically define `game_name`, `rules`, `max_players`, and implement:
    - `get_state(seat)` -> `dict` (single-player) OR `(private, public, state)` 3-tuple
    - `get_actions(seat)` -> `list[action_spec]`
    - `on_action(seat, name, params)` -> `str | list[event] | dict[seat, list[event]] | None`
    """

    protocol_version: str = PROTOCOL_VERSION
    game_name: str = ""
    max_players: int = 1
    rules: str = ""
    allow_reset: bool = False
    http_data: bool = False
    allow_debug: bool = False
    expose_thoughts: str = "off"

    def __init__(self) -> None:
        self.phase: str = "waiting"
        self.players: dict[str, dict[str, Any]] = {}
        self.active_seat: str | None = None
        self.winner: str | None = None
        self._seqs: dict[str, int] = {}
        self._last_actions: dict[str, list[dict[str, Any]]] = {}

    @property
    def is_full(self) -> bool:
        return len(self.players) >= self.max_players

    def add_player(self, name: str) -> str:
        """Allocate the lowest unused seat id (avoids collisions after waiting-phase disconnects)."""
        seat = next(
            (f"player_{i}" for i in range(1, self.max_players + 1) if f"player_{i}" not in self.players),
            f"player_{len(self.players) + 1}",
        )
        self.players[seat] = {"name": name}
        self._seqs[seat] = 0
        self._last_actions[seat] = []
        return seat

    def finish(self, winner: str | None = None) -> None:
        """Mark the match finished and clear `active_seat`."""
        self.phase = "finished"
        self.active_seat = None
        self.winner = winner

    # ------------------------------------------------------------------ hooks

    def on_start(self) -> str | list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None:
        """Called once when the room fills. Defaults to giving the turn to `player_1`."""
        self.active_seat = "player_1"
        return None

    def on_reset(self, seed: int | str | None = None) -> str | list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None:
        """Optional hook called on `reset` when `allow_reset = True`."""
        self.winner = None
        self.phase = "playing"
        return self.on_start()

    def get_state(self, seat: str) -> dict[str, Any] | tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Return `state` dict (single-player) or `(private, public, state)` tuple."""
        raise NotImplementedError("Subclasses must implement get_state(seat).")

    def get_actions(self, seat: str) -> list[dict[str, Any]]:
        """Return legal v1.0 `actions` for `seat` while it may act."""
        raise NotImplementedError("Subclasses must implement get_actions(seat).")

    def on_action(
        self,
        seat: str,
        name: str,
        params: dict[str, Any],
    ) -> str | list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None:
        """Apply a validated action and return optional event text/list/per-seat dict."""
        raise NotImplementedError("Subclasses must implement on_action(seat, name, params).")

    def get_public_state(self) -> dict[str, Any]:
        """Optional public-only state projection for `view='public'` spectators.

        Defaults to `{}` (fail-closed) so single-player or private dict state is
        never leaked to unauthenticated spectators unless explicitly overridden.
        """
        return {}

    def get_http_asset(self, seat: str | None, view: str, asset_id: str) -> tuple[bytes, str] | None:
        """Optional hook for HTTP `GET /assets/<id>`. Return `(data, content_type)` or None (404).

        Raise `PermissionError` to return HTTP 403.
        """
        return None

    def get_http_query(self, seat: str | None, view: str, topic: str) -> Any:
        """Optional hook for HTTP `GET /query/<topic>`. Return JSON-serializable object or None (404).

        Raise `PermissionError` to return HTTP 403.
        """
        return None

    def get_replay(self) -> dict[str, Any] | None:
        """Optional hook for HTTP `GET /replay` when `phase == 'finished'`."""
        return None

    def on_debug_state(self, patch: dict[str, Any]) -> dict[str, Any] | None:
        """Optional hook for HTTP `POST /debug/state` (disabled by default).

        Apply `patch` to internal state and return a JSON-serializable summary dict.
        Raise `ValueError` for invalid patch fields (HTTP 400).
        Return `None` (default) when debug state injection is not implemented (HTTP 501).
        """
        return None

    # --------------------------------------------------------- internal helpers

    def _unpack_state(self, seat: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        raw = self.get_state(seat)
        if isinstance(raw, tuple) and len(raw) == 3:
            priv, pub, st = raw
            return (
                copy.deepcopy(priv) if isinstance(priv, dict) else {},
                copy.deepcopy(pub) if isinstance(pub, dict) else {},
                copy.deepcopy(st) if isinstance(st, dict) else {},
            )
        if isinstance(raw, dict):
            return {}, {}, copy.deepcopy(raw)
        return {}, {}, {}

    # --------------------------------------------------------- server contract

    def start_game(self) -> dict[str, dict[str, Any]]:
        self.phase = "playing"
        raw_events = self.on_start()
        per_seat = _normalize_events(raw_events, list(self.players.keys()), default_urgency="interrupt")
        return {sid: self.build_frame(sid, per_seat[sid], increment_seq=True) for sid in self.players}

    def reset_game(self, seed: int | str | None = None) -> dict[str, dict[str, Any]]:
        """Reset game state while keeping `seq` strictly monotonically increasing."""
        for sid in self.players:
            self._last_actions[sid] = []
        self.phase = "playing"
        raw_events = self.on_reset(seed)
        per_seat = _normalize_events(raw_events, list(self.players.keys()), default_urgency="interrupt")
        return {sid: self.build_frame(sid, per_seat[sid], increment_seq=True) for sid in self.players}

    def apply_debug_state(self, patch: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
        """Apply a debug state patch and rebuild per-seat frames if the match is active."""
        result = self.on_debug_state(patch)
        if result is None:
            return None, {}
        frames: dict[str, dict[str, Any]] = {}
        if self.players and self.phase != "waiting":
            frames = {sid: self.build_frame(sid, events=None, increment_seq=True) for sid in self.players}
        return result, frames

    def build_frame(
        self,
        seat: str,
        events: list[dict[str, Any]] | None = None,
        *,
        increment_seq: bool = True,
    ) -> dict[str, Any]:
        if increment_seq:
            self._seqs[seat] = self._seqs.get(seat, 0) + 1

        priv, pub, state = self._unpack_state(seat)
        may_act = self.phase not in ("waiting", "finished") and (self.active_seat is None or self.active_seat == seat)
        actions = [_compact_action_spec(a) for a in self.get_actions(seat)] if may_act else []
        self._last_actions[seat] = actions

        frame: dict[str, Any] = {
            "type": "frame",
            "seq": self._seqs.get(seat, 0),
            "state": state,
            "actions": actions,
        }
        if self.phase != "playing":
            frame["phase"] = self.phase
        if priv or pub:
            self_obj: dict[str, Any] = {}
            if priv:
                self_obj["private"] = priv
            if pub:
                self_obj["public"] = pub
            frame["self"] = self_obj
        if events:
            frame["events"] = copy.deepcopy(events)
        return frame

    def build_snapshot_frame(self, seat: str) -> dict[str, Any]:
        """Reconnect / sync snapshot — preserves current `seq`."""
        if self.phase == "waiting":
            return {
                "type": "frame",
                "seq": self._seqs.get(seat, 0),
                "phase": "waiting",
                "state": {},
                "actions": [],
            }
        return self.build_frame(seat, events=None, increment_seq=False)

    def build_spectator_frame(self, view: str = "public", target_seat: str | None = None) -> dict[str, Any]:
        """Read-only spectator projection (`public`, `seat`, or `omniscient`).

        Pure read: MUST NOT mutate `_seqs`, `_last_actions`, or adapter state.
        """
        if view == "seat" and target_seat and target_seat in self.players:
            priv, pub, state = self._unpack_state(target_seat)
            frame: dict[str, Any] = {
                "type": "frame",
                "seq": self._seqs.get(target_seat, 0),
                "role": "spectator",
                "view": "seat",
                "state": state,
                "actions": [],
            }
            if self.phase != "playing":
                frame["phase"] = self.phase
            if priv or pub:
                self_obj: dict[str, Any] = {}
                if priv:
                    self_obj["private"] = priv
                if pub:
                    self_obj["public"] = pub
                frame["self"] = self_obj
            return frame

        seq = max(self._seqs.values(), default=0)
        state = copy.deepcopy(self.get_public_state())
        if view == "omniscient":
            players_view: dict[str, Any] = {}
            for sid in self.players:
                priv, pub, _ = self._unpack_state(sid)
                players_view[sid] = {"private": priv, "public": pub}
            state["players"] = players_view
        else:
            view = "public"

        frame = {
            "type": "frame",
            "seq": seq,
            "role": "spectator",
            "view": view,
            "state": state,
            "actions": [],
        }
        if self.phase != "playing":
            frame["phase"] = self.phase
        return frame

    def apply_action(
        self,
        seat: str,
        seq: Any,
        name: Any,
        params: Any,
    ) -> tuple[bool, str | None, str, dict[str, dict[str, Any]]]:
        if seat not in self.players:
            return False, "seat_invalid", f"Unknown seat: {seat!r}", {}
        if self.phase in ("waiting", "finished") or (self.active_seat is not None and self.active_seat != seat):
            return False, "not_your_turn", "Not your turn.", {}
        if seq is not None and (not is_strict_int(seq) or seq < 0):
            return False, "invalid_params", "Field 'seq' must be a non-negative integer.", {}
        if not isinstance(name, str) or not name:
            return False, "invalid_params", "Field 'name' must be a non-empty string.", {}

        expected_seq = self._seqs.get(seat, 0)
        legal = self._last_actions.get(seat, [])
        action_spec = next((a for a in legal if a.get("name") == name), None)
        if action_spec is None:
            if seq is not None and seq != expected_seq:
                return False, "stale_frame", f"Expected seq {expected_seq}, got {seq}.", {}
            return False, "illegal_action", f"Action '{name}' is not available in seq {expected_seq}.", {}

        sync_mode = action_spec.get("sync", "strict")
        if seq is None:
            if sync_mode != "immediate":
                return False, "invalid_params", f"Field 'seq' is required for strict action '{name}'.", {}
        elif seq != expected_seq:
            return False, "stale_frame", f"Expected seq {expected_seq}, got {seq}.", {}

        schema = action_spec.get("params") or {}
        if not isinstance(schema, dict):
            schema = {}
        err = validate_params(schema, params)
        if err is not None:
            return False, "invalid_params", err, {}

        raw_events = self.on_action(seat, name, params if isinstance(params, dict) else {})
        per_seat = _normalize_events(raw_events, list(self.players.keys()))
        frames = {sid: self.build_frame(sid, per_seat[sid], increment_seq=True) for sid in self.players}
        return True, None, "", frames


def create_server(
    game_cls: type[GameAdapter],
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    error_recovery: str | None = "legal_list",
    **server_kwargs: Any,
) -> Any:
    """Instantiate a pure v1.0 `GameJackServer` configured for a `GameAdapter` subclass."""
    from gamejack.server import GameJackServer

    return GameJackServer(
        game_cls,
        host=host,
        port=port,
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
    """Blocking convenience entry point to run a v1.0 `GameAdapter` subclass locally."""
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
