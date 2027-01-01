"""Reference tick-level kernel for GameJack In protocol (v1.4 slim first-phase).

Pure in-memory state machine with injectable fake clock (no network, no sleep).
"""

from __future__ import annotations

import copy
import json
import math
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable


TERMINAL_GOAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
RECOVERABLE_PAUSE_STATES = frozenset({"pause", "menu"})
UNRECOVERABLE_STATES = frozenset({"cutscene", "level_change", "dead"})
VALID_STATE_POLICIES = frozenset({"run", "pause", "cancel"})
DEFAULT_STATE_POLICIES: dict[str, str] = {
    "gameplay": "run",
    "pause": "pause",
    "menu": "pause",
    "cutscene": "cancel",
    "level_change": "cancel",
    "dead": "cancel",
}


@dataclass
class ActionDef:
    name: str
    kind: str  # "act" | "signal" | "goal"
    channel: str | None = None
    mode: str | None = None  # "absolute" | "rate" | "delta" (signal only)
    mix: str = "exclusive"  # "exclusive" | "additive"
    delta_tick_limit: float | list[float] | None = None
    max_ttl_ms: int = 5000
    hold_ms: int = 300
    max_seq_lag: int | None = None
    interrupts_goal: bool = True
    on_own_signal: str = "ignore"  # "ignore" | "cancel"
    available_in: list[str] = field(default_factory=lambda: ["gameplay"])
    max_duration_ms: int | None = None
    default_value: Any = None
    value_type: str | None = None  # "number" | "bool" | "vec2" | "vec3"
    supports_commit: bool = False

    def resolved_channel(self) -> str:
        return self.channel or self.name

    def resolved_default(self) -> Any:
        if self.default_value is not None:
            return copy.deepcopy(self.default_value)
        if self.value_type == "bool":
            return False
        if self.value_type == "number":
            return 0.0
        if self.value_type == "vec2":
            return [0.0, 0.0]
        if self.value_type == "vec3":
            return [0.0, 0.0, 0.0]
        return 0.0


@dataclass
class ActorRegistration:
    actor: str
    target: str
    priority: int


@dataclass
class GoalInstance:
    actor: str
    target: str
    goal_id: str
    action: str
    channel: str
    params: dict[str, Any]
    status: str = "running"
    reason: str | None = None
    elapsed_sim_ms: int = 0


@dataclass
class SignalState:
    actor: str
    target: str
    action: str
    channel: str
    value: Any
    expires_at_ms: int
    expired: bool = False
    hold_ms: int = 300


@dataclass
class ChannelState:
    target: str
    channel: str
    owner: str | None = None
    owner_action: str | None = None
    hold_until_ms: int = 0
    goal_key: tuple[str, str] | None = None
    acted_this_tick: bool = False
    max_active_hold_ms: int = 0


@dataclass
class TickResult:
    seq: int
    acks: list[dict[str, Any]] = field(default_factory=list)
    goal_events: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    applied_deltas: dict[tuple[str, str], list[Any]] = field(default_factory=dict)
    applied_acts: list[dict[str, Any]] = field(default_factory=list)


KNOWN_REQUEST_FIELDS = frozenset({"type", "id", "actor", "action", "params", "state_seq", "goal_id"})


def _normalize_json_value(v: Any) -> Any:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        if math.isfinite(f) and f.is_integer():
            return int(f)
        return f
    if isinstance(v, dict):
        return {k: _normalize_json_value(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_normalize_json_value(item) for item in v]
    return v


def _canonical_fingerprint(msg: dict[str, Any]) -> str:
    filtered = {k: _normalize_json_value(v) for k, v in msg.items() if k in KNOWN_REQUEST_FIELDS}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _is_finite_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_default_value(val: Any, default: Any) -> bool:
    if isinstance(val, bool) or isinstance(default, bool):
        return val is default
    if isinstance(val, (int, float)) and isinstance(default, (int, float)):
        return abs(float(val) - float(default)) <= 1e-9
    if isinstance(val, list) and isinstance(default, list) and len(val) == len(default):
        return all(abs(float(a) - float(b)) <= 1e-9 for a, b in zip(val, default))
    return val == default


class InProcessor:
    """Tick-level reference kernel for GameJack In protocol (v1.4)."""

    def __init__(
        self,
        action_defs: dict[str, ActionDef],
        clock_ms: Callable[[], int] | None = None,
        *,
        dedup_ttl_ms: int = 60_000,
        dedup_max_entries: int = 1000,
        state_policies: dict[str, str] | None = None,
    ) -> None:
        self.action_defs = dict(action_defs)
        self._clock_ms = clock_ms or (lambda: 0)
        self.dedup_ttl_ms = dedup_ttl_ms
        self.dedup_max_entries = dedup_max_entries
        self.state_policies: dict[str, str] = dict(DEFAULT_STATE_POLICIES)
        if state_policies:
            for st, pol in state_policies.items():
                if pol not in VALID_STATE_POLICIES:
                    raise ValueError(f"Invalid state policy {pol!r} for state {st!r}")
                self.state_policies[st] = pol

        self.current_seq: int = 0
        self.game_state: str = "gameplay"

        self._conn_gen: dict[str, int] = {}
        self._conn_actors: dict[str, list[str]] = {}
        self._actors: dict[str, ActorRegistration] = {}
        self._actor_conn: dict[str, tuple[str, int]] = {}

        self._queue: list[tuple[int, str, dict[str, Any]]] = []
        self._arrival_counter: int = 0

        self._dedup: dict[str, OrderedDict[str, tuple[str, dict[str, Any], int]]] = {}
        self._running_goal_starts: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] = {}

        self._active_goals: dict[tuple[str, str], GoalInstance] = {}
        self._terminal_goals: dict[str, OrderedDict[str, tuple[GoalInstance, int]]] = {}
        self._signals: dict[tuple[str, str], SignalState] = {}
        self._channels: dict[tuple[str, str], ChannelState] = {}
        self._pending_state_change: str | None = None

    # ------------------------------------------------------------------
    # Connection & state API
    # ------------------------------------------------------------------

    def register_connection(
        self,
        connection_id: str,
        connection_gen: int,
        registrations: list[ActorRegistration],
    ) -> None:
        self._conn_gen[connection_id] = connection_gen
        self._conn_actors[connection_id] = [r.actor for r in registrations]
        for reg in registrations:
            self._actors[reg.actor] = reg
            self._actor_conn[reg.actor] = (connection_id, connection_gen)

    def disconnect(self, connection_id: str, connection_gen: int) -> None:
        if self._conn_gen.get(connection_id) != connection_gen:
            return
        actors = list(self._conn_actors.pop(connection_id, []))
        self._conn_gen.pop(connection_id, None)
        for actor in actors:
            if self._actor_conn.get(actor) != (connection_id, connection_gen):
                continue
            self._actor_conn.pop(actor, None)
            self._cleanup_actor_on_disconnect(actor)

    def set_game_state(self, new_state: str) -> None:
        if new_state == self.game_state:
            return
        self.game_state = new_state
        self._pending_state_change = new_state

    def enqueue(self, connection_id: str, msg: dict[str, Any]) -> None:
        self._arrival_counter += 1
        self._queue.append((self._arrival_counter, connection_id, copy.deepcopy(msg)))

    # ------------------------------------------------------------------
    # Inspection helpers
    # ------------------------------------------------------------------

    def get_channel_owner(self, target: str, channel: str) -> str | None:
        ch = self._channels.get((target, channel))
        return ch.owner if ch else None

    def get_goal(self, actor: str, goal_id: str) -> GoalInstance | None:
        active = self._active_goals.get((actor, goal_id))
        if active is not None:
            return active
        self._evict_terminal_goals(actor, self._clock_ms())
        entry = self._terminal_goals.get(actor, {}).get(goal_id)
        return entry[0] if entry is not None else None

    def get_effective_signal(self, target: str, action: str) -> Any:
        adef = self.action_defs[action]
        if adef.mode == "delta":
            return adef.resolved_default()
        ch = self._channels.get((target, adef.resolved_channel()))
        if ch is None or ch.owner is None:
            return adef.resolved_default()
        if ch.goal_key is not None and ch.goal_key[0] == ch.owner:
            return adef.resolved_default()
        sig = self._signals.get((ch.owner, action))
        if sig is not None and not sig.expired:
            return copy.deepcopy(sig.value)
        return adef.resolved_default()

    # ------------------------------------------------------------------
    # Main tick loop
    # ------------------------------------------------------------------

    def tick(self, dt_sim_ms: int = 16) -> TickResult:
        now = self._clock_ms()
        self.current_seq += 1
        frozen_seq = self.current_seq
        result = TickResult(seq=frozen_seq)
        additive_used: dict[tuple[str, str], list[float] | float] = {}

        if self._pending_state_change is not None:
            self._apply_state_change_cleanup(self._pending_state_change, result, now)
            self._pending_state_change = None

        if self._state_policy(self.game_state) != "pause":
            for goal in list(self._active_goals.values()):
                adef = self.action_defs[goal.action]
                goal.elapsed_sim_ms += dt_sim_ms
                if adef.max_duration_ms is not None and goal.elapsed_sim_ms > adef.max_duration_ms:
                    self._finish_goal(goal, "failed", "timeout", result, now)

        for ch in self._channels.values():
            ch.acted_this_tick = False
            ch.max_active_hold_ms = 0

        # Step 1: expire signals & release idle owners
        for sig in list(self._signals.values()):
            if not sig.expired and now >= sig.expires_at_ms:
                sig.expired = True
                sig.value = self.action_defs[sig.action].resolved_default()

        for ch in self._channels.values():
            if ch.owner is None or ch.goal_key is not None or now < ch.hold_until_ms:
                continue
            if self._actor_has_active_signal(ch.owner, ch.target, ch.channel, now):
                continue
            ch.owner = None
            ch.owner_action = None
            ch.hold_until_ms = 0

        # Step 2: elect owner for unowned channels from active exclusive signals
        candidates: dict[tuple[str, str], list[tuple[int, str, SignalState]]] = {}
        for sig in self._signals.values():
            if not self._is_signal_active(sig, now):
                continue
            adef = self.action_defs[sig.action]
            if adef.mix != "exclusive":
                continue
            reg = self._actors.get(sig.actor)
            if reg is not None:
                candidates.setdefault((sig.target, sig.channel), []).append((-reg.priority, sig.actor, sig))

        for (target, channel), cands in candidates.items():
            ch = self._get_or_create_channel(target, channel)
            if ch.owner is not None:
                continue
            cands.sort(key=lambda item: (item[0], item[1]))
            _, winner, sig = cands[0]
            ch.owner = winner
            ch.owner_action = sig.action
            ch.hold_until_ms = now + sig.hold_ms

        # Step 3: stable sort by (priority desc, actor asc, arrival_idx asc)
        pending = self._queue
        self._queue = []
        sortable: list[tuple[int, str, int, str, dict[str, Any]]] = []
        for arrival_idx, conn_id, msg in pending:
            actor_name, prio = self._peek_actor_priority(conn_id, msg)
            sortable.append((-prio, actor_name, arrival_idx, conn_id, msg))
        sortable.sort(key=lambda item: (item[0], item[1], item[2]))

        # Step 4: execute each message
        for _, _, _, conn_id, msg in sortable:
            mtype = msg.get("type")
            if mtype == "signal":
                self._handle_signal(conn_id, msg, now, result, additive_used)
            elif mtype == "act":
                self._handle_act(conn_id, msg, now, frozen_seq, result)
            elif mtype in ("goal.start", "goal.commit", "goal.cancel"):
                self._handle_goal(conn_id, msg, now, frozen_seq, result)
            else:
                result.acks.append({"id": msg.get("id"), "ok": False, "code": "malformed"})

        # Step 5: renew hold_ms for active/acted owners
        for ch in self._channels.values():
            if ch.owner is None:
                continue
            max_hold = ch.max_active_hold_ms
            for sig in self._signals.values():
                if sig.actor == ch.owner and sig.target == ch.target and sig.channel == ch.channel:
                    if self._is_signal_active(sig, now):
                        max_hold = max(max_hold, sig.hold_ms)
            if (ch.acted_this_tick or max_hold > 0) and max_hold > 0:
                ch.hold_until_ms = max(ch.hold_until_ms, now + max_hold)

        return result

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _handle_signal(
        self,
        conn_id: str,
        msg: dict[str, Any],
        now: int,
        result: TickResult,
        additive_used: dict[tuple[str, str], list[float] | float],
    ) -> None:
        reg, err = self._resolve_actor(conn_id, msg)
        if err or reg is None:
            result.warnings.append({"code": err or "actor_unauthorized", "action": msg.get("action")})
            return

        action = msg.get("action")
        if not isinstance(action, str) or action not in self.action_defs:
            result.warnings.append({"code": "unknown_action", "action": action})
            return
        adef = self.action_defs[action]
        if adef.kind != "signal" or adef.mode not in ("absolute", "rate", "delta"):
            result.warnings.append({"code": "invalid_params", "action": action})
            return

        ttl_ms = msg.get("ttl_ms")
        if adef.mode == "delta":
            if ttl_ms is not None:
                result.warnings.append({"code": "invalid_params", "action": action})
                return
            is_revoke = False
        else:
            if not isinstance(ttl_ms, int) or isinstance(ttl_ms, bool):
                result.warnings.append({"code": "malformed", "action": action})
                return
            is_revoke = ttl_ms <= 0

        if "value" not in msg:
            result.warnings.append({"code": "malformed", "action": action})
            return
        norm_val, val_err = self._validate_signal_value(adef, msg["value"])
        if val_err is not None:
            result.warnings.append({"code": val_err, "action": action})
            return

        if not is_revoke and self.game_state not in adef.available_in:
            return

        channel = adef.resolved_channel()
        ch = self._get_or_create_channel(reg.target, channel)

        if is_revoke:
            sig = self._signals.get((reg.actor, action))
            if sig is not None:
                sig.expired = True
                sig.value = adef.resolved_default()
            return

        if adef.mix == "additive":
            if ch.goal_key is not None:
                g = self._active_goals.get(ch.goal_key)
                if g is not None and g.status == "running" and self._actors[g.actor].priority > reg.priority:
                    return
            clamped = self._apply_additive_limit(reg.target, channel, adef, norm_val, additive_used)
            if not _is_default_value(clamped, adef.resolved_default()):
                result.applied_deltas.setdefault((reg.target, channel), []).append(clamped)
            return

        is_active = True if adef.mode == "absolute" else not _is_default_value(norm_val, adef.resolved_default())
        if adef.mode in ("absolute", "rate"):
            self._signals[(reg.actor, action)] = SignalState(
                actor=reg.actor,
                target=reg.target,
                action=action,
                channel=channel,
                value=copy.deepcopy(norm_val),
                expires_at_ms=now + min(ttl_ms, adef.max_ttl_ms),
                expired=False,
                hold_ms=adef.hold_ms,
            )

        # Own running goal on this channel
        if ch.goal_key is not None and ch.goal_key[0] == reg.actor:
            if adef.on_own_signal == "cancel" and is_active:
                g = self._active_goals[ch.goal_key]
                self._finish_goal(g, "cancelled", None, result, now)
                ch.owner = reg.actor
                ch.owner_action = action
                ch.acted_this_tick = True
                ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
                ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
                if adef.mode == "delta":
                    result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
            return

        # Other actor's running goal on this channel
        if ch.goal_key is not None:
            other_goal = self._active_goals[ch.goal_key]
            if not is_active or reg.priority <= self._actors[other_goal.actor].priority:
                return
            self._finish_goal(other_goal, "interrupted", "slot_override", result, now)
            ch.owner = reg.actor
            ch.owner_action = action
            ch.acted_this_tick = True
            ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
            ch.hold_until_ms = now + adef.hold_ms
            if adef.mode == "delta":
                result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
            return

        if ch.owner == reg.actor:
            if is_active:
                ch.owner_action = action
                ch.acted_this_tick = True
                ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
                ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
                if adef.mode == "delta":
                    result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
            return

        owner_prio = self._actors[ch.owner].priority if ch.owner and ch.owner in self._actors else -10**9
        if is_active and (ch.owner is None or reg.priority > owner_prio):
            ch.owner = reg.actor
            ch.owner_action = action
            ch.acted_this_tick = True
            ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
            ch.hold_until_ms = now + adef.hold_ms
            if adef.mode == "delta":
                result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)

    def _handle_act(
        self, conn_id: str, msg: dict[str, Any], now: int, frozen_seq: int, result: TickResult
    ) -> None:
        req_id = msg.get("id")
        if not isinstance(req_id, str) or not req_id or not isinstance(msg.get("action"), str):
            result.acks.append({"id": req_id, "ok": False, "code": "malformed"})
            return
        reg, err = self._resolve_actor(conn_id, msg)
        if err or reg is None:
            result.acks.append({"id": req_id, "ok": False, "code": err or "actor_unauthorized"})
            return

        hit, cached = self._dedup_lookup(reg.actor, req_id, msg, now)
        if hit and cached is not None:
            result.acks.append(cached)
            return

        action = msg["action"]
        if action not in self.action_defs:
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "unknown_action"}, now, result)
            return
        adef = self.action_defs[action]
        if adef.kind != "act":
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)
            return
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)
            return
        if self.game_state not in adef.available_in:
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "not_controllable"}, now, result)
            return
        seq_err = self._check_state_seq(adef, msg.get("state_seq"), frozen_seq)
        if seq_err:
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": seq_err}, now, result)
            return

        ch = self._get_or_create_channel(reg.target, adef.resolved_channel())
        bypass_other_goal = False
        if ch.goal_key is not None:
            g = self._active_goals[ch.goal_key]
            if g.actor == reg.actor:
                if adef.interrupts_goal:
                    self._finish_goal(g, "cancelled", None, result, now)
            else:
                if reg.priority <= self._actors[g.actor].priority:
                    self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "slot_busy"}, now, result)
                    return
                if adef.interrupts_goal:
                    self._finish_goal(g, "interrupted", "slot_override", result, now)
                else:
                    bypass_other_goal = True
        elif ch.owner is not None and ch.owner != reg.actor:
            if reg.priority <= self._actors[ch.owner].priority:
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "slot_busy"}, now, result)
                return

        if not bypass_other_goal:
            if adef.hold_ms == 0:
                if ch.owner is not None and ch.owner != reg.actor:
                    ch.owner = None
                    ch.owner_action = None
                    ch.hold_until_ms = 0
            else:
                if ch.owner == reg.actor:
                    ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
                else:
                    ch.owner = reg.actor
                    ch.hold_until_ms = now + adef.hold_ms
                ch.owner_action = action
                ch.acted_this_tick = True
                ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)

        result.applied_acts.append({"actor": reg.actor, "target": reg.target, "action": action, "params": copy.deepcopy(params)})
        self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": True}, now, result)

    def _handle_goal(
        self, conn_id: str, msg: dict[str, Any], now: int, frozen_seq: int, result: TickResult
    ) -> None:
        mtype = msg["type"]
        req_id = msg.get("id")
        goal_id = msg.get("goal_id")
        if not isinstance(req_id, str) or not req_id or not isinstance(goal_id, str) or not goal_id:
            result.acks.append({"id": req_id, "ok": False, "code": "malformed"})
            return
        if mtype == "goal.start" and not isinstance(msg.get("action"), str):
            result.acks.append({"id": req_id, "ok": False, "code": "malformed"})
            return
        reg, err = self._resolve_actor(conn_id, msg)
        if err or reg is None:
            result.acks.append({"id": req_id, "ok": False, "code": err or "actor_unauthorized"})
            return

        hit, cached = self._dedup_lookup(reg.actor, req_id, msg, now)
        if hit and cached is not None:
            result.acks.append(cached)
            return

        if mtype == "goal.start":
            self._evict_terminal_goals(reg.actor, now)
            if (reg.actor, goal_id) in self._active_goals or goal_id in self._terminal_goals.get(reg.actor, {}):
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "id_conflict"}, now, result)
                return
            action = msg["action"]
            if action not in self.action_defs:
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "unknown_action"}, now, result)
                return
            adef = self.action_defs[action]
            if adef.kind != "goal":
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)
                return
            params = msg.get("params") or {}
            if not isinstance(params, dict):
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)
                return
            if self.game_state not in adef.available_in:
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "not_controllable"}, now, result)
                return
            seq_err = self._check_state_seq(adef, msg.get("state_seq"), frozen_seq)
            if seq_err:
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": seq_err}, now, result)
                return

            channel = adef.resolved_channel()
            ch = self._get_or_create_channel(reg.target, channel)
            if ch.goal_key is not None:
                old = self._active_goals[ch.goal_key]
                if old.actor != reg.actor and reg.priority <= self._actors[old.actor].priority:
                    self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "slot_busy"}, now, result)
                    return
                if old.actor == reg.actor:
                    self._finish_goal(old, "cancelled", None, result, now, release_owner=False)
                else:
                    self._finish_goal(old, "interrupted", "slot_override", result, now)
            elif ch.owner is not None and ch.owner != reg.actor:
                if reg.priority <= self._actors[ch.owner].priority:
                    self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "slot_busy"}, now, result)
                    return

            goal = GoalInstance(
                actor=reg.actor,
                target=reg.target,
                goal_id=goal_id,
                action=action,
                channel=channel,
                params=copy.deepcopy(params),
            )
            self._active_goals[(reg.actor, goal_id)] = goal
            # Clear own stored signals on this channel so cancelled goal does not resurrect stale signal
            for sig_key in [
                k for k, s in self._signals.items() if k[0] == reg.actor and s.target == reg.target and s.channel == channel
            ]:
                self._signals.pop(sig_key, None)
            if ch.owner == reg.actor:
                ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
            else:
                ch.owner = reg.actor
                ch.hold_until_ms = now + adef.hold_ms
            ch.owner_action = action
            ch.goal_key = (reg.actor, goal_id)
            ch.acted_this_tick = True
            ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)

            ack = {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "running"}
            self._running_goal_starts[(reg.actor, goal_id)] = (req_id, _canonical_fingerprint(msg), copy.deepcopy(ack))
            self._finish_req(reg.actor, req_id, msg, ack, now, result)
            return

        goal = self.get_goal(reg.actor, goal_id)
        if mtype == "goal.cancel":
            if goal is None:
                self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": True, "code": "noop"}, now, result)
                return
            if goal.status in TERMINAL_GOAL_STATUSES:
                self._finish_req(
                    reg.actor, req_id, msg, {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": goal.status}, now, result
                )
                return
            self._finish_goal(goal, "cancelled", None, result, now)
            self._finish_req(
                reg.actor, req_id, msg, {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "cancelled"}, now, result
            )
            return

        # goal.commit
        if goal is None or goal.status in TERMINAL_GOAL_STATUSES:
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "goal_not_active"}, now, result)
            return
        adef = self.action_defs[goal.action]
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)
            return
        if self.game_state not in adef.available_in:
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "not_controllable"}, now, result)
            return
        if not adef.supports_commit:
            self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "unsupported"}, now, result)
            return
        if params:
            goal.params.update(copy.deepcopy(params))
        self._finish_goal(goal, "succeeded", None, result, now)
        self._finish_req(
            reg.actor, req_id, msg, {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "succeeded"}, now, result
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _peek_actor_priority(self, conn_id: str, msg: dict[str, Any]) -> tuple[str, int]:
        explicit = msg.get("actor")
        if isinstance(explicit, str) and explicit in self._actors:
            return explicit, self._actors[explicit].priority
        actors = self._conn_actors.get(conn_id, [])
        if len(actors) == 1 and actors[0] in self._actors:
            a = actors[0]
            return a, self._actors[a].priority
        return ("", -10**9)

    def _resolve_actor(self, conn_id: str, msg: dict[str, Any]) -> tuple[ActorRegistration | None, str | None]:
        conn_actors = self._conn_actors.get(conn_id)
        if not conn_actors:
            return None, "actor_unauthorized"
        explicit = msg.get("actor")
        if explicit is None:
            if len(conn_actors) > 1:
                return None, "malformed"
            actor = conn_actors[0]
        else:
            if not isinstance(explicit, str) or not explicit:
                return None, "malformed"
            if explicit not in conn_actors:
                return None, "actor_unauthorized"
            actor = explicit
        reg = self._actors.get(actor)
        return (reg, None) if reg is not None else (None, "actor_unauthorized")

    def _dedup_lookup(self, actor: str, req_id: str, msg: dict[str, Any], now: int) -> tuple[bool, dict[str, Any] | None]:
        self._evict_dedup(actor, now)
        fp = _canonical_fingerprint(msg)
        for (g_actor, g_id), (start_id, start_fp, start_ack) in self._running_goal_starts.items():
            if g_actor == actor and start_id == req_id:
                if start_fp != fp:
                    return True, {"id": req_id, "ok": False, "code": "id_conflict"}
                ack = dict(start_ack)
                goal = self.get_goal(actor, g_id)
                if goal is not None:
                    ack["goal_status"] = goal.status
                return True, ack

        table = self._dedup.get(actor)
        if table is None or req_id not in table:
            return False, None
        stored_fp, stored_ack, _ = table[req_id]
        if stored_fp != fp:
            return True, {"id": req_id, "ok": False, "code": "id_conflict"}
        ack = dict(stored_ack)
        if msg.get("type") == "goal.start" and ack.get("ok"):
            goal = self.get_goal(actor, msg.get("goal_id", ""))
            if goal is not None:
                ack["goal_status"] = goal.status
        return True, ack

    def _finish_req(
        self, actor: str, req_id: str, msg: dict[str, Any], ack: dict[str, Any], now: int, result: TickResult
    ) -> None:
        if ack.get("code") not in ("actor_unauthorized", "id_conflict"):
            table = self._dedup.setdefault(actor, OrderedDict())
            table[req_id] = (_canonical_fingerprint(msg), copy.deepcopy(ack), now)
            table.move_to_end(req_id)
            self._evict_dedup(actor, now)
        result.acks.append(ack)

    def _evict_dedup(self, actor: str, now: int) -> None:
        table = self._dedup.get(actor)
        if table:
            while table:
                oldest_id, (_, _, ts) = next(iter(table.items()))
                if len(table) > self.dedup_max_entries or (now - ts) > self.dedup_ttl_ms:
                    table.pop(oldest_id)
                else:
                    break
        self._evict_terminal_goals(actor, now)

    def _evict_terminal_goals(self, actor: str, now: int) -> None:
        table = self._terminal_goals.get(actor)
        if not table:
            return
        while table:
            oldest_gid, (_, ts) = next(iter(table.items()))
            if len(table) > self.dedup_max_entries or (now - ts) > self.dedup_ttl_ms:
                table.pop(oldest_gid)
            else:
                break

    def _validate_signal_value(self, adef: ActionDef, val: Any) -> tuple[Any, str | None]:
        vtype = adef.value_type
        if vtype == "bool":
            return (val, None) if isinstance(val, bool) else (None, "invalid_params")
        if vtype == "number":
            return (float(val), None) if _is_finite_number(val) else (None, "invalid_params")
        if vtype in ("vec2", "vec3"):
            expected_len = 2 if vtype == "vec2" else 3
            if not isinstance(val, list) or len(val) != expected_len or not all(_is_finite_number(x) for x in val):
                return None, "invalid_params"
            return [float(x) for x in val], None
        return val, None

    def _apply_additive_limit(
        self,
        target: str,
        channel: str,
        adef: ActionDef,
        val: Any,
        additive_used: dict[tuple[str, str], list[float] | float],
    ) -> Any:
        limit = adef.delta_tick_limit
        if limit is None:
            return val
        key = (target, channel)
        if isinstance(val, list) and isinstance(limit, list):
            used = additive_used.get(key)
            if not isinstance(used, list):
                used = [0.0] * len(val)
                additive_used[key] = used
            out: list[float] = []
            for i, v in enumerate(val):
                lim = abs(float(limit[i]))
                target_sum = max(-lim, min(lim, used[i] + float(v)))
                clamped = target_sum - used[i]
                used[i] = target_sum
                out.append(clamped)
            return out
        if isinstance(val, (int, float)) and isinstance(limit, (int, float)):
            used_f = float(additive_used.get(key, 0.0))
            lim_f = abs(float(limit))
            target_sum_f = max(-lim_f, min(lim_f, used_f + float(val)))
            clamped_f = target_sum_f - used_f
            additive_used[key] = target_sum_f
            return clamped_f
        return val

    def _check_state_seq(self, adef: ActionDef, state_seq: Any, frozen_seq: int) -> str | None:
        if state_seq is None:
            return None
        if not isinstance(state_seq, int) or isinstance(state_seq, bool):
            return "invalid_params"
        if adef.max_seq_lag is None:
            return None
        if state_seq < frozen_seq - adef.max_seq_lag or state_seq > frozen_seq:
            return "seq_stale"
        return None

    def _get_or_create_channel(self, target: str, channel: str) -> ChannelState:
        key = (target, channel)
        ch = self._channels.get(key)
        if ch is None:
            ch = ChannelState(target=target, channel=channel)
            self._channels[key] = ch
        return ch

    def _is_signal_active(self, sig: SignalState, now: int) -> bool:
        if sig.expired or now >= sig.expires_at_ms:
            return False
        adef = self.action_defs[sig.action]
        if adef.mode == "absolute":
            return True
        return not _is_default_value(sig.value, adef.resolved_default())

    def _actor_has_active_signal(self, actor: str, target: str, channel: str, now: int) -> bool:
        return any(
            s.actor == actor and s.target == target and s.channel == channel and self._is_signal_active(s, now)
            for s in self._signals.values()
        )

    def _finish_goal(
        self,
        goal: GoalInstance,
        status: str,
        reason: str | None,
        result: TickResult,
        now: int,
        *,
        release_owner: bool = True,
    ) -> None:
        if goal.status in TERMINAL_GOAL_STATUSES:
            return
        goal.status = status
        goal.reason = reason
        key = (goal.actor, goal.goal_id)
        self._active_goals.pop(key, None)
        term_table = self._terminal_goals.setdefault(goal.actor, OrderedDict())
        term_table[goal.goal_id] = (goal, now)
        term_table.move_to_end(goal.goal_id)
        self._evict_terminal_goals(goal.actor, now)
        self._running_goal_starts.pop(key, None)
        ch = self._channels.get((goal.target, goal.channel))
        if ch is not None and ch.goal_key == key:
            ch.goal_key = None
            if release_owner and status in ("cancelled", "interrupted") and ch.owner == goal.actor:
                ch.owner = None
                ch.owner_action = None
                ch.hold_until_ms = 0
        result.goal_events.append({"actor": goal.actor, "goal_id": goal.goal_id, "status": status, "reason": reason})

    def _cleanup_actor_on_disconnect(self, actor: str) -> None:
        now = self._clock_ms()
        for key in [k for k in self._signals if k[0] == actor]:
            self._signals.pop(key, None)
        for ch in self._channels.values():
            if ch.owner == actor:
                ch.owner = None
                ch.owner_action = None
                ch.hold_until_ms = 0
        for goal in list(self._active_goals.values()):
            if goal.actor == actor:
                goal.status = "cancelled"
                goal.reason = "disconnected"
                key = (actor, goal.goal_id)
                self._active_goals.pop(key, None)
                term_table = self._terminal_goals.setdefault(actor, OrderedDict())
                term_table[goal.goal_id] = (goal, now)
                term_table.move_to_end(goal.goal_id)
                self._evict_terminal_goals(actor, now)
                self._running_goal_starts.pop(key, None)
                ch = self._channels.get((goal.target, goal.channel))
                if ch is not None and ch.goal_key == key:
                    ch.goal_key = None

    def _state_policy(self, state: str) -> str:
        return self.state_policies.get(state, "run")

    def _apply_state_change_cleanup(self, new_state: str, result: TickResult, now: int) -> None:
        for key, sig in list(self._signals.items()):
            if new_state not in self.action_defs[sig.action].available_in:
                self._signals.pop(key, None)
                ch = self._channels.get((sig.target, sig.channel))
                if ch is not None and ch.owner == sig.actor:
                    ch.hold_until_ms = 0
                    if ch.goal_key is None:
                        ch.owner = None
                        ch.owner_action = None

        for ch in self._channels.values():
            if ch.owner is None or ch.owner_action is None:
                continue
            owner_adef = self.action_defs.get(ch.owner_action)
            if owner_adef is not None and new_state not in owner_adef.available_in:
                if not self._actor_has_active_signal(ch.owner, ch.target, ch.channel, now):
                    ch.hold_until_ms = 0
                    if ch.goal_key is None:
                        ch.owner = None
                        ch.owner_action = None

        if self._state_policy(new_state) == "cancel":
            for goal in list(self._active_goals.values()):
                if new_state not in self.action_defs[goal.action].available_in:
                    self._finish_goal(goal, "cancelled", "state_changed", result, now)
