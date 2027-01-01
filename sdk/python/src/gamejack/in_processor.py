"""Reference tick-level kernel for GameJack In protocol (v1.3).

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


@dataclass
class ActionDef:
    name: str
    kind: str  # "act" | "signal" | "goal"
    channels: list[str] | None = None
    mode: str | None = None  # "absolute" | "rate" | "delta" (signal only)
    mix: str = "exclusive"  # "exclusive" | "additive"
    delta_tick_limit: float | list[float] | None = None
    on_timeout: str = "default"  # "default" | "keep_last"
    max_ttl_ms: int = 5000
    hold_ms: int = 300
    max_seq_lag: int | None = None
    require_seq: bool = False
    interrupts_goal: bool = True
    on_own_signal: str = "ignore"  # "ignore" | "cancel"
    available_in: list[str] = field(default_factory=lambda: ["gameplay"])
    max_duration_ms: int | None = None
    reference_frame: str = "world"
    default_value: Any = None
    value_type: str | None = None  # "number" | "bool" | "vec2" | "vec3" | "pose7"
    supports_commit: bool = False
    scope_param: str | None = None
    scopes_param: str | None = None

    def resolved_channels(self) -> list[str]:
        return list(self.channels) if self.channels else [self.name]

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
    allowed_scopes: set[str] | None = None


@dataclass
class GoalInstance:
    actor: str
    target: str
    goal_id: str
    action: str
    params: dict[str, Any]
    slots: list[tuple[str, str, str | None]]
    status: str = "running"  # "running" | terminal
    reason: str | None = None
    elapsed_sim_ms: int = 0
    scope_values: tuple[str | None, ...] = ()


@dataclass
class SignalState:
    actor: str
    target: str
    action: str
    channel: str
    value: Any
    expires_at_ms: int
    expired: bool = False
    in_keep_last: bool = False
    revoked: bool = False
    hold_ms: int = 300


@dataclass
class ChannelState:
    target: str
    channel: str
    scope: str | None
    owner: str | None = None
    hold_until_ms: int = 0
    goal_key: tuple[str, str] | None = None
    acted_this_tick: bool = False
    max_active_hold_ms: int = 0
    # Separated from owner so keep_last remains readable after owner releases
    held_values: dict[str, tuple[str, Any]] = field(default_factory=dict)  # action -> (actor, value)


@dataclass
class TickResult:
    seq: int
    acks: list[dict[str, Any]] = field(default_factory=list)
    goal_events: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    applied_deltas: dict[tuple[str, str], list[Any]] = field(default_factory=dict)
    applied_acts: list[dict[str, Any]] = field(default_factory=list)


def _canonical_fingerprint(msg: dict[str, Any]) -> str:
    cleaned = {k: v for k, v in msg.items() if k != "ts_ms"}
    return json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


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
    """Tick-level reference implementation of GameJack In protocol (v1.3)."""

    def __init__(
        self,
        action_defs: dict[str, ActionDef],
        clock_ms: Callable[[], int] | None = None,
        *,
        supports_batch: bool = True,
        dedup_ttl_ms: int = 60_000,
        dedup_max_entries: int = 1000,
    ) -> None:
        self.action_defs = dict(action_defs)
        self._clock_ms = clock_ms or (lambda: 0)
        self.supports_batch = supports_batch
        self.dedup_ttl_ms = dedup_ttl_ms
        self.dedup_max_entries = dedup_max_entries

        self.current_seq: int = 0
        self.game_state: str = "gameplay"

        # Connections & actors
        self._conn_gen: dict[str, int] = {}
        self._conn_actors: dict[str, list[str]] = {}
        self._actors: dict[str, ActorRegistration] = {}
        self._actor_conn: dict[str, tuple[str, int]] = {}

        # Queued messages for next tick: (arrival_idx, connection_id, conn_gen, msg)
        self._queue: list[tuple[int, str, int, dict[str, Any]]] = []
        self._arrival_counter: int = 0

        # Idempotency per actor: actor -> OrderedDict[id, (fingerprint, ack_dict, created_ms)]
        self._dedup: dict[str, OrderedDict[str, tuple[str, dict[str, Any], int]]] = {}
        # Running goals keep their start dedup record separately so sliding window never evicts them
        self._running_goal_starts: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] = {}

        # Goals: (actor, goal_id) -> GoalInstance
        self._goals: dict[tuple[str, str], GoalInstance] = {}
        # Signal storage: (actor, action) -> SignalState
        self._signals: dict[tuple[str, str], SignalState] = {}
        # Channel states: (target, channel, scope) -> ChannelState
        self._channels: dict[tuple[str, str, str | None], ChannelState] = {}
        # Pending state transitions
        self._pending_state_change: str | None = None

    # ------------------------------------------------------------------
    # Connection & game-state API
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
            return  # Stale disconnect from older generation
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
        gen = self._conn_gen.get(connection_id, -1)
        self._arrival_counter += 1
        self._queue.append((self._arrival_counter, connection_id, gen, copy.deepcopy(msg)))

    # ------------------------------------------------------------------
    # Inspection helpers
    # ------------------------------------------------------------------

    def get_channel_owner(self, target: str, channel: str, scope: str | None = None) -> str | None:
        ch = self._channels.get((target, channel, scope))
        return ch.owner if ch else None

    def get_goal(self, actor: str, goal_id: str) -> GoalInstance | None:
        return self._goals.get((actor, goal_id))

    def get_effective_signal(self, target: str, action: str) -> Any:
        adef = self.action_defs[action]
        if adef.mode == "delta":
            return adef.resolved_default()
        channel = adef.resolved_channels()[0]
        ch = self._channels.get((target, channel, None))
        if ch is None:
            return adef.resolved_default()

        # If owner has a running goal on this channel (or any overlapping scope), do not read owner's signal
        if ch.owner is not None:
            if self._actor_has_running_goal_on_channel(ch.owner, target, channel):
                return adef.resolved_default()
            sig = self._signals.get((ch.owner, action))
            if sig is not None and not sig.revoked:
                if not sig.expired or sig.in_keep_last:
                    return copy.deepcopy(sig.value)
            return adef.resolved_default()

        # Unowned channel: keep_last held value remains readable until takeover/cleanup
        held = ch.held_values.get(action)
        if held is not None:
            return copy.deepcopy(held[1])
        return adef.resolved_default()

    # ------------------------------------------------------------------
    # Main simulation tick
    # ------------------------------------------------------------------

    def tick(self, dt_sim_ms: int = 16) -> TickResult:
        now = self._clock_ms()
        self.current_seq += 1
        frozen_seq = self.current_seq
        result = TickResult(seq=frozen_seq)
        additive_used: dict[tuple[str, str], list[float] | float] = {}

        # Handle pending game state transition cleanup
        if self._pending_state_change is not None:
            self._apply_state_change_cleanup(self._pending_state_change, result)
            self._pending_state_change = None

        # Advance sim_time for running goals only outside pause/menu
        if self.game_state not in RECOVERABLE_PAUSE_STATES:
            for goal in list(self._goals.values()):
                if goal.status != "running":
                    continue
                adef = self.action_defs[goal.action]
                goal.elapsed_sim_ms += dt_sim_ms
                if adef.max_duration_ms is not None and goal.elapsed_sim_ms > adef.max_duration_ms:
                    self._finish_goal(goal, "failed", "timeout", result)

        # Reset per-tick markers
        for ch in self._channels.values():
            ch.acted_this_tick = False
            ch.max_active_hold_ms = 0

        # Step 1: expire signals & release idle owners whose hold_ms elapsed
        self._step1_expire_and_release(now)

        # Step 2: elect owner for unowned channels from active exclusive signals
        self._step2_elect_unowned(now)

        # Step 3: drain queue & stable sort by (priority desc, actor asc, arrival_idx asc)
        pending = self._queue
        self._queue = []
        sortable: list[tuple[int, str, int, str, int, dict[str, Any]]] = []
        for arrival_idx, conn_id, gen, msg in pending:
            actor_name, prio = self._peek_actor_priority(conn_id, msg)
            sortable.append((-prio, actor_name, arrival_idx, conn_id, gen, msg))
        sortable.sort(key=lambda item: (item[0], item[1], item[2]))

        # Step 4: process messages in deterministic order
        for _, _, _, conn_id, gen, msg in sortable:
            self._process_top_level(conn_id, gen, msg, now, frozen_seq, result, additive_used)

        # Step 5: renew hold_ms for owners active or acted this tick
        self._step5_renew_hold(now)
        return result

    # ------------------------------------------------------------------
    # Tick steps
    # ------------------------------------------------------------------

    def _step1_expire_and_release(self, now: int) -> None:
        for sig in list(self._signals.values()):
            if sig.revoked or sig.expired:
                continue
            if now >= sig.expires_at_ms:
                adef = self.action_defs[sig.action]
                sig.expired = True
                if adef.on_timeout == "keep_last":
                    sig.in_keep_last = True
                    ch = self._get_or_create_channel(sig.target, sig.channel, None)
                    if ch.owner == sig.actor:
                        ch.held_values[sig.action] = (sig.actor, copy.deepcopy(sig.value))
                else:
                    sig.value = adef.resolved_default()

        for ch in self._channels.values():
            if ch.owner is None:
                continue
            if ch.goal_key is not None:
                continue
            if now < ch.hold_until_ms:
                continue
            if self._actor_has_active_signal_on_channel(ch.owner, ch.target, ch.channel, now):
                continue
            # Release owner; keep_last held_values remain intact on ch
            ch.owner = None
            ch.hold_until_ms = 0

    def _step2_elect_unowned(self, now: int) -> None:
        # Group active exclusive signals by (target, channel)
        candidates: dict[tuple[str, str], list[tuple[int, str, SignalState]]] = {}
        for sig in self._signals.values():
            if not self._is_signal_active(sig, now):
                continue
            adef = self.action_defs[sig.action]
            if adef.mix != "exclusive":
                continue
            reg = self._actors.get(sig.actor)
            if reg is None:
                continue
            candidates.setdefault((sig.target, sig.channel), []).append((-reg.priority, sig.actor, sig))

        for (target, channel), cands in candidates.items():
            ch = self._get_or_create_channel(target, channel, None)
            if ch.owner is not None:
                continue
            cands.sort(key=lambda item: (item[0], item[1]))
            _, winner, sig = cands[0]
            # Must not collide with a running higher-or-equal priority scoped goal
            if self._has_blocking_scoped_goal(target, channel, winner):
                continue
            ch.owner = winner
            ch.held_values.clear()
            ch.hold_until_ms = now + sig.hold_ms

    def _step5_renew_hold(self, now: int) -> None:
        for ch in self._channels.values():
            if ch.owner is None:
                continue
            max_hold = ch.max_active_hold_ms
            for sig in self._signals.values():
                if sig.actor == ch.owner and sig.target == ch.target and sig.channel == ch.channel:
                    if self._is_signal_active(sig, now):
                        max_hold = max(max_hold, sig.hold_ms)
            if ch.acted_this_tick or max_hold > 0:
                if max_hold > 0:
                    ch.hold_until_ms = max(ch.hold_until_ms, now + max_hold)

    # ------------------------------------------------------------------
    # Message dispatch & pipeline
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
        if reg is None:
            return None, "actor_unauthorized"
        return reg, None

    def _process_top_level(
        self,
        conn_id: str,
        gen: int,
        msg: dict[str, Any],
        now: int,
        frozen_seq: int,
        result: TickResult,
        additive_used: dict[tuple[str, str], list[float] | float],
    ) -> None:
        mtype = msg.get("type")
        if mtype == "batch":
            self._handle_batch(conn_id, msg, now, frozen_seq, result, additive_used)
        elif mtype == "signal":
            self._handle_signal(conn_id, msg, now, result, additive_used, in_batch=False)
        elif mtype == "act":
            self._handle_act(conn_id, msg, now, frozen_seq, result)
        elif mtype in ("goal.start", "goal.update", "goal.commit", "goal.cancel"):
            self._handle_goal(conn_id, msg, now, frozen_seq, result)
        else:
            ack = {"id": msg.get("id"), "ok": False, "code": "malformed"}
            result.acks.append(ack)

    # ------------------------------------------------------------------
    # Idempotency helpers
    # ------------------------------------------------------------------

    def _dedup_lookup(
        self, actor: str, req_id: str, msg: dict[str, Any], now: int
    ) -> tuple[bool, dict[str, Any] | None]:
        self._evict_dedup(actor, now)
        fp = _canonical_fingerprint(msg)

        # Check running goal start records first
        for (g_actor, g_id), (start_id, start_fp, start_ack) in self._running_goal_starts.items():
            if g_actor == actor and start_id == req_id:
                if start_fp != fp:
                    return True, {"id": req_id, "ok": False, "code": "id_conflict"}
                goal = self._goals.get((actor, g_id))
                ack = dict(start_ack)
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
            goal = self._goals.get((actor, msg.get("goal_id", "")))
            if goal is not None:
                ack["goal_status"] = goal.status
        return True, ack

    def _dedup_store(self, actor: str, req_id: str, msg: dict[str, Any], ack: dict[str, Any], now: int) -> None:
        if ack.get("code") in ("actor_unauthorized", "id_conflict"):
            return
        fp = _canonical_fingerprint(msg)
        table = self._dedup.setdefault(actor, OrderedDict())
        table[req_id] = (fp, copy.deepcopy(ack), now)
        table.move_to_end(req_id)
        self._evict_dedup(actor, now)

    def _evict_dedup(self, actor: str, now: int) -> None:
        table = self._dedup.get(actor)
        if not table:
            return
        while table:
            oldest_id, (_, _, ts) = next(iter(table.items()))
            if len(table) > self.dedup_max_entries or (now - ts) > self.dedup_ttl_ms:
                table.pop(oldest_id)
            else:
                break

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    def _handle_signal(
        self,
        conn_id: str,
        msg: dict[str, Any],
        now: int,
        result: TickResult,
        additive_used: dict[tuple[str, str], list[float] | float],
        *,
        in_batch: bool,
        inherited_actor: ActorRegistration | None = None,
    ) -> tuple[bool, str | None]:
        reg = inherited_actor
        if reg is None:
            reg, err = self._resolve_actor(conn_id, msg)
            if err or reg is None:
                result.warnings.append({"code": err or "actor_unauthorized", "action": msg.get("action")})
                return False, err or "actor_unauthorized"

        action = msg.get("action")
        if not isinstance(action, str) or action not in self.action_defs:
            result.warnings.append({"code": "unknown_action", "action": action})
            return False, "unknown_action"

        adef = self.action_defs[action]
        if adef.kind != "signal" or adef.mode not in ("absolute", "rate", "delta"):
            result.warnings.append({"code": "invalid_params", "action": action})
            return False, "invalid_params"

        ttl_ms = msg.get("ttl_ms")
        if adef.mode == "delta":
            if ttl_ms is not None:
                result.warnings.append({"code": "invalid_params", "action": action})
                return False, "invalid_params"
            is_revoke = False
        else:
            if not isinstance(ttl_ms, int) or isinstance(ttl_ms, bool):
                result.warnings.append({"code": "malformed", "action": action})
                return False, "malformed"
            is_revoke = ttl_ms <= 0

        # Validate & normalize value (skip value write on revoke, still check presence)
        if "value" not in msg:
            result.warnings.append({"code": "malformed", "action": action})
            return False, "malformed"
        norm_val, val_err = self._validate_signal_value(adef, msg["value"])
        if val_err is not None:
            result.warnings.append({"code": val_err, "action": action})
            return False, val_err

        # State gating (ttl_ms <= 0 revoke always allowed)
        if not is_revoke and self.game_state not in adef.available_in:
            return False, "not_controllable"

        channel = adef.resolved_channels()[0]
        ch = self._get_or_create_channel(reg.target, channel, None)

        # Case 1: Explicit revoke (ttl_ms <= 0)
        if is_revoke:
            sig = self._signals.get((reg.actor, action))
            if sig is not None:
                sig.expired = True
                sig.revoked = False
                if adef.on_timeout == "keep_last":
                    sig.in_keep_last = True
                    if ch.owner == reg.actor:
                        ch.held_values[action] = (reg.actor, copy.deepcopy(sig.value))
                else:
                    sig.in_keep_last = False
                    sig.value = adef.resolved_default()
            return True, None

        # Case 2: Additive delta
        if adef.mix == "additive":
            if self._has_higher_priority_goal_on_channel(reg.target, channel, reg.priority):
                return False, "slot_busy"
            clamped = self._apply_additive_limit(reg.target, channel, adef, norm_val, additive_used)
            if not _is_default_value(clamped, adef.resolved_default()):
                result.applied_deltas.setdefault((reg.target, channel), []).append(clamped)
            return True, None

        # Compute activity & store (for absolute/rate: always store even if suppressed!)
        if adef.mode == "absolute":
            is_active = True
        else:
            is_active = not _is_default_value(norm_val, adef.resolved_default())

        if adef.mode in ("absolute", "rate"):
            clamped_ttl = min(ttl_ms, adef.max_ttl_ms)
            self._signals[(reg.actor, action)] = SignalState(
                actor=reg.actor,
                target=reg.target,
                action=action,
                channel=channel,
                value=copy.deepcopy(norm_val),
                expires_at_ms=now + clamped_ttl,
                expired=False,
                in_keep_last=False,
                revoked=False,
                hold_ms=adef.hold_ms,
            )

        # Case 3: Own running goal on this channel
        if self._actor_has_running_goal_on_channel(reg.actor, reg.target, channel):
            if adef.on_own_signal == "cancel" and is_active:
                self._cancel_actor_goals_on_channel(reg.actor, reg.target, channel, "cancelled", None, result)
                ch.owner = reg.actor
                ch.held_values.clear()
                ch.acted_this_tick = True
                ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
                ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
                if adef.mode == "delta" and is_active:
                    result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
                return True, None
            # Default: ignore
            return False, "slot_busy"

        # Case 4: Exclusive arbitration
        # Check blocking scoped goals from other actors
        blocking_goals = self._other_running_goals_on_channel(reg.actor, reg.target, channel)
        if blocking_goals:
            max_other_prio = max(self._actors[g.actor].priority for g in blocking_goals)
            if not is_active or reg.priority <= max_other_prio:
                return False, "slot_busy"
            # Interrupt all lower-priority goals on this channel
            for g in blocking_goals:
                self._finish_goal(g, "interrupted", "slot_override", result)
            ch.owner = reg.actor
            ch.held_values.clear()
            ch.acted_this_tick = True
            ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
            ch.hold_until_ms = now + adef.hold_ms  # New owner: fresh hold_ms
            if adef.mode == "delta":
                result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
            return True, None

        if ch.owner == reg.actor:
            if is_active:
                ch.acted_this_tick = True
                ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
                ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
                if adef.mode == "delta":
                    result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
            return True, None

        if ch.owner is None:
            if is_active:
                ch.owner = reg.actor
                ch.held_values.clear()
                ch.acted_this_tick = True
                ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
                ch.hold_until_ms = now + adef.hold_ms
                if adef.mode == "delta":
                    result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
            # Default signal on unowned channel counts as success (especially in batch)
            return True, None

        # Channel owned by another actor (no goal)
        owner_reg = self._actors.get(ch.owner)
        owner_prio = owner_reg.priority if owner_reg else -10**9
        if is_active and reg.priority > owner_prio:
            ch.owner = reg.actor
            ch.held_values.clear()
            ch.acted_this_tick = True
            ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)
            ch.hold_until_ms = now + adef.hold_ms  # New owner: do not inherit previous hold_until
            if adef.mode == "delta":
                result.applied_deltas.setdefault((reg.target, channel), []).append(norm_val)
            return True, None

        # Suppressed
        return False, "slot_busy"

    # ------------------------------------------------------------------
    # Act handling
    # ------------------------------------------------------------------

    def _handle_act(
        self,
        conn_id: str,
        msg: dict[str, Any],
        now: int,
        frozen_seq: int,
        result: TickResult,
        *,
        inherited_actor: ActorRegistration | None = None,
    ) -> dict[str, Any]:
        req_id = msg.get("id")
        if not isinstance(req_id, str) or not req_id or not isinstance(msg.get("action"), str):
            ack = {"id": req_id, "ok": False, "code": "malformed"}
            result.acks.append(ack)
            return ack

        reg = inherited_actor
        if reg is None:
            reg, err = self._resolve_actor(conn_id, msg)
            if err or reg is None:
                ack = {"id": req_id, "ok": False, "code": err or "actor_unauthorized"}
                result.acks.append(ack)
                return ack

        hit, cached = self._dedup_lookup(reg.actor, req_id, msg, now)
        if hit and cached is not None:
            result.acks.append(cached)
            return cached

        action = msg["action"]
        if action not in self.action_defs:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "unknown_action"}, now, result)
        adef = self.action_defs[action]
        if adef.kind != "act":
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)

        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)

        scopes, scope_err = self._extract_and_authorize_scopes(reg, adef, params)
        if scope_err:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": scope_err}, now, result)

        if self.game_state not in adef.available_in:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "not_controllable"}, now, result)

        seq_err = self._check_state_seq(adef, msg.get("state_seq"), frozen_seq)
        if seq_err:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": seq_err}, now, result)

        slots = [(reg.target, ch_name, sc) for ch_name in adef.resolved_channels() for sc in scopes]
        ok_arb, goals_to_interrupt, bypass_other_goal = self._check_slots_for_act(reg, adef, slots)
        if not ok_arb:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "slot_busy"}, now, result)

        # Execute side effects
        for g in goals_to_interrupt:
            reason = "slot_override" if g.actor != reg.actor else None
            status = "interrupted" if g.actor != reg.actor else "cancelled"
            self._finish_goal(g, status, reason, result)

        if not bypass_other_goal:
            for slot in slots:
                ch = self._get_or_create_channel(*slot)
                if adef.hold_ms == 0:
                    # Does not take owner; if we interrupted someone, release channel
                    if ch.owner is not None and ch.owner != reg.actor:
                        ch.owner = None
                        ch.hold_until_ms = 0
                else:
                    if ch.owner == reg.actor:
                        ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
                    else:
                        ch.owner = reg.actor
                        ch.held_values.clear()
                        ch.hold_until_ms = now + adef.hold_ms
                    ch.acted_this_tick = True
                    ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)

        result.applied_acts.append(
            {
                "actor": reg.actor,
                "target": reg.target,
                "action": action,
                "params": copy.deepcopy(params),
                "aim_delta_before_act": copy.deepcopy(result.applied_deltas.get((reg.target, "aim"), [])),
            }
        )
        return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": True}, now, result)

    # ------------------------------------------------------------------
    # Goal handling
    # ------------------------------------------------------------------

    def _handle_goal(
        self,
        conn_id: str,
        msg: dict[str, Any],
        now: int,
        frozen_seq: int,
        result: TickResult,
        *,
        inherited_actor: ActorRegistration | None = None,
    ) -> dict[str, Any]:
        mtype = msg["type"]
        req_id = msg.get("id")
        goal_id = msg.get("goal_id")
        if not isinstance(req_id, str) or not req_id or not isinstance(goal_id, str) or not goal_id:
            ack = {"id": req_id, "ok": False, "code": "malformed"}
            result.acks.append(ack)
            return ack
        if mtype == "goal.start" and not isinstance(msg.get("action"), str):
            ack = {"id": req_id, "ok": False, "code": "malformed"}
            result.acks.append(ack)
            return ack

        reg = inherited_actor
        if reg is None:
            reg, err = self._resolve_actor(conn_id, msg)
            if err or reg is None:
                ack = {"id": req_id, "ok": False, "code": err or "actor_unauthorized"}
                result.acks.append(ack)
                return ack

        hit, cached = self._dedup_lookup(reg.actor, req_id, msg, now)
        if hit and cached is not None:
            result.acks.append(cached)
            return cached

        if mtype == "goal.start":
            return self._handle_goal_start(reg, req_id, goal_id, msg, now, frozen_seq, result)

        # goal.update / goal.commit / goal.cancel: locate goal first to look up action_defs
        goal = self._goals.get((reg.actor, goal_id))
        if mtype == "goal.cancel":
            if goal is None:
                return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": True, "code": "noop"}, now, result)
            if goal.status in TERMINAL_GOAL_STATUSES:
                return self._finish_req(
                    reg.actor,
                    req_id,
                    msg,
                    {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": goal.status},
                    now,
                    result,
                )
            self._finish_goal(goal, "cancelled", None, result)
            return self._finish_req(
                reg.actor,
                req_id,
                msg,
                {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "cancelled"},
                now,
                result,
            )

        # goal.update / goal.commit
        if goal is None or goal.status in TERMINAL_GOAL_STATUSES:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "goal_not_active"}, now, result)

        adef = self.action_defs[goal.action]
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)

        if self.game_state not in adef.available_in:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "not_controllable"}, now, result)

        if mtype == "goal.update":
            new_params = copy.deepcopy(params) if params is not None else {}
            new_scopes, sc_err = self._extract_and_authorize_scopes(reg, adef, new_params)
            if sc_err:
                return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": sc_err}, now, result)
            if tuple(new_scopes) != goal.scope_values:
                return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)
            goal.params = new_params
            return self._finish_req(
                reg.actor, req_id, msg, {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "running"}, now, result
            )

        # goal.commit
        if not adef.supports_commit:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "unsupported"}, now, result)
        if params:
            goal.params.update(copy.deepcopy(params))
        self._finish_goal(goal, "succeeded", None, result)
        return self._finish_req(
            reg.actor, req_id, msg, {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "succeeded"}, now, result
        )

    def _handle_goal_start(
        self,
        reg: ActorRegistration,
        req_id: str,
        goal_id: str,
        msg: dict[str, Any],
        now: int,
        frozen_seq: int,
        result: TickResult,
    ) -> dict[str, Any]:
        # Existing successfully created goal_id with a different id -> id_conflict
        if (reg.actor, goal_id) in self._goals:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "id_conflict"}, now, result)

        action = msg["action"]
        if action not in self.action_defs:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "unknown_action"}, now, result)
        adef = self.action_defs[action]
        if adef.kind != "goal":
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)

        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "invalid_params"}, now, result)

        scopes, scope_err = self._extract_and_authorize_scopes(reg, adef, params)
        if scope_err:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": scope_err}, now, result)

        if self.game_state not in adef.available_in:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "not_controllable"}, now, result)

        seq_err = self._check_state_seq(adef, msg.get("state_seq"), frozen_seq)
        if seq_err:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": seq_err}, now, result)

        slots = [(reg.target, ch_name, sc) for ch_name in adef.resolved_channels() for sc in scopes]
        ok_arb, goals_to_cancel = self._check_slots_for_goal_start(reg, slots)
        if not ok_arb:
            return self._finish_req(reg.actor, req_id, msg, {"id": req_id, "ok": False, "code": "slot_busy"}, now, result)

        for g in goals_to_cancel:
            if g.actor == reg.actor:
                self._finish_goal(g, "cancelled", None, result)
            else:
                self._finish_goal(g, "interrupted", "slot_override", result)

        goal = GoalInstance(
            actor=reg.actor,
            target=reg.target,
            goal_id=goal_id,
            action=action,
            params=copy.deepcopy(params),
            slots=slots,
            scope_values=tuple(scopes),
        )
        self._goals[(reg.actor, goal_id)] = goal
        for slot in slots:
            ch = self._get_or_create_channel(*slot)
            if ch.owner == reg.actor:
                ch.hold_until_ms = max(ch.hold_until_ms, now + adef.hold_ms)
            else:
                ch.owner = reg.actor
                ch.held_values.clear()
                ch.hold_until_ms = now + adef.hold_ms
            ch.goal_key = (reg.actor, goal_id)
            ch.acted_this_tick = True
            ch.max_active_hold_ms = max(ch.max_active_hold_ms, adef.hold_ms)

        ack = {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "running"}
        self._running_goal_starts[(reg.actor, goal_id)] = (req_id, _canonical_fingerprint(msg), copy.deepcopy(ack))
        return self._finish_req(reg.actor, req_id, msg, ack, now, result)

    # ------------------------------------------------------------------
    # Batch handling
    # ------------------------------------------------------------------

    def _handle_batch(
        self,
        conn_id: str,
        msg: dict[str, Any],
        now: int,
        frozen_seq: int,
        result: TickResult,
        additive_used: dict[tuple[str, str], list[float] | float],
    ) -> None:
        batch_id = msg.get("id")
        if not self.supports_batch:
            result.acks.append({"id": batch_id, "ok": False, "code": "unsupported"})
            return
        if not isinstance(batch_id, str) or not batch_id:
            result.acks.append({"id": batch_id, "ok": False, "code": "batch_invalid"})
            return

        reg, err = self._resolve_actor(conn_id, msg)
        if err or reg is None:
            result.acks.append({"id": batch_id, "ok": False, "code": err or "actor_unauthorized"})
            return

        hit, cached = self._dedup_lookup(reg.actor, batch_id, msg, now)
        if hit and cached is not None:
            result.acks.append(cached)
            return

        items = msg.get("items")
        if not isinstance(items, list) or len(items) == 0:
            self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
            return

        # Pre-validate all items before executing any item
        for item in items:
            if not isinstance(item, dict):
                self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
                return
            itype = item.get("type")
            if itype == "batch" or itype not in ("signal", "act", "goal.start", "goal.update", "goal.commit", "goal.cancel"):
                self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
                return
            item_actor = item.get("actor")
            if item_actor is not None and item_actor != reg.actor:
                self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
                return
            if itype == "signal":
                if not isinstance(item.get("action"), str) or "value" not in item:
                    self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
                    return
            elif itype == "act":
                if not isinstance(item.get("id"), str) or not item["id"] or not isinstance(item.get("action"), str):
                    self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
                    return
            else:  # goal.*
                if not isinstance(item.get("id"), str) or not item["id"] or not isinstance(item.get("goal_id"), str) or not item["goal_id"]:
                    self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
                    return
                if itype == "goal.start" and not isinstance(item.get("action"), str):
                    self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": False, "code": "batch_invalid"}, now, result)
                    return

        # Execute items strictly in order, stop on first error
        for idx, item in enumerate(items):
            itype = item["type"]
            if itype == "signal":
                ok_sig, code_sig = self._handle_signal(
                    conn_id, item, now, result, additive_used, in_batch=True, inherited_actor=reg
                )
                if not ok_sig:
                    self._finish_req(
                        reg.actor,
                        batch_id,
                        msg,
                        {"id": batch_id, "ok": False, "code": code_sig, "failed_index": idx},
                        now,
                        result,
                    )
                    return
            elif itype == "act":
                sub_ack = self._handle_act(conn_id, item, now, frozen_seq, result, inherited_actor=reg)
                if not sub_ack["ok"]:
                    self._finish_req(
                        reg.actor,
                        batch_id,
                        msg,
                        {"id": batch_id, "ok": False, "code": sub_ack.get("code"), "failed_index": idx},
                        now,
                        result,
                    )
                    return
            else:
                sub_ack = self._handle_goal(conn_id, item, now, frozen_seq, result, inherited_actor=reg)
                if not sub_ack["ok"]:
                    self._finish_req(
                        reg.actor,
                        batch_id,
                        msg,
                        {"id": batch_id, "ok": False, "code": sub_ack.get("code"), "failed_index": idx},
                        now,
                        result,
                    )
                    return

        self._finish_req(reg.actor, batch_id, msg, {"id": batch_id, "ok": True}, now, result)

    # ------------------------------------------------------------------
    # Validation, arbitration & cleanup helpers
    # ------------------------------------------------------------------

    def _finish_req(
        self, actor: str, req_id: str, msg: dict[str, Any], ack: dict[str, Any], now: int, result: TickResult
    ) -> dict[str, Any]:
        self._dedup_store(actor, req_id, msg, ack, now)
        result.acks.append(ack)
        return ack

    def _validate_signal_value(self, adef: ActionDef, val: Any) -> tuple[Any, str | None]:
        vtype = adef.value_type
        if vtype == "bool":
            return (val, None) if isinstance(val, bool) else (None, "invalid_params")
        if vtype == "number":
            return (float(val), None) if _is_finite_number(val) else (None, "invalid_params")
        if vtype in ("vec2", "vec3", "pose7"):
            expected_len = {"vec2": 2, "vec3": 3, "pose7": 7}[vtype]
            if not isinstance(val, list) or len(val) != expected_len or not all(_is_finite_number(x) for x in val):
                return None, "invalid_params"
            floats = [float(x) for x in val]
            if vtype == "pose7":
                qx, qy, qz, qw = floats[3:7]
                norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
                if norm < 1e-6:
                    return None, "invalid_params"
                floats[3:7] = [qx / norm, qy / norm, qz / norm, qw / norm]
            return floats, None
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
                rem = max(0.0, float(limit[i]) - abs(used[i]))
                clamped = max(-rem, min(rem, float(v)))
                used[i] += clamped
                out.append(clamped)
            return out
        if isinstance(val, (int, float)) and isinstance(limit, (int, float)):
            used_f = float(additive_used.get(key, 0.0))
            rem = max(0.0, float(limit) - abs(used_f))
            clamped = max(-rem, min(rem, float(val)))
            additive_used[key] = used_f + clamped
            return clamped
        return val

    def _extract_and_authorize_scopes(
        self, reg: ActorRegistration, adef: ActionDef, params: dict[str, Any]
    ) -> tuple[list[str | None], str | None]:
        scopes: list[str | None] = []
        if adef.scopes_param and adef.scopes_param in params:
            raw = params[adef.scopes_param]
            if not isinstance(raw, list) or not raw or not all(isinstance(x, str) and x for x in raw):
                return [], "invalid_params"
            scopes = list(dict.fromkeys(raw))
        elif adef.scope_param and adef.scope_param in params:
            raw = params[adef.scope_param]
            if not isinstance(raw, str) or not raw:
                return [], "invalid_params"
            scopes = [raw]
        else:
            scopes = [None]

        if reg.allowed_scopes is not None:
            for sc in scopes:
                if sc is not None and sc not in reg.allowed_scopes:
                    return [], "actor_unauthorized"
        return scopes, None

    def _check_state_seq(self, adef: ActionDef, state_seq: Any, frozen_seq: int) -> str | None:
        if state_seq is None:
            return "seq_stale" if adef.require_seq else None
        if not isinstance(state_seq, int) or isinstance(state_seq, bool):
            return "invalid_params"
        if adef.max_seq_lag is None:
            return None
        if state_seq < frozen_seq - adef.max_seq_lag or state_seq > frozen_seq:
            return "seq_stale"
        return None

    def _overlapping_channels(self, target: str, channel: str, scope: str | None) -> list[ChannelState]:
        out: list[ChannelState] = []
        for (t, c, s), ch in self._channels.items():
            if t != target or c != channel:
                continue
            if scope is None or s is None or s == scope:
                out.append(ch)
        return out

    def _check_slots_for_act(
        self, reg: ActorRegistration, adef: ActionDef, slots: list[tuple[str, str, str | None]]
    ) -> tuple[bool, list[GoalInstance], bool]:
        goals_to_interrupt: dict[tuple[str, str], GoalInstance] = {}
        bypass_other_goal = False
        for target, channel, scope in slots:
            for ch in self._overlapping_channels(target, channel, scope):
                if ch.goal_key is not None:
                    g = self._goals.get(ch.goal_key)
                    if g is not None and g.status == "running":
                        if g.actor == reg.actor:
                            if adef.interrupts_goal:
                                goals_to_interrupt[ch.goal_key] = g
                        else:
                            other_prio = self._actors[g.actor].priority
                            if reg.priority <= other_prio:
                                return False, [], False
                            if adef.interrupts_goal:
                                goals_to_interrupt[ch.goal_key] = g
                            else:
                                bypass_other_goal = True
                elif ch.owner is not None and ch.owner != reg.actor:
                    owner_prio = self._actors[ch.owner].priority
                    if reg.priority <= owner_prio:
                        return False, [], False
        return True, list(goals_to_interrupt.values()), bypass_other_goal

    def _check_slots_for_goal_start(
        self, reg: ActorRegistration, slots: list[tuple[str, str, str | None]]
    ) -> tuple[bool, list[GoalInstance]]:
        goals_to_cancel: dict[tuple[str, str], GoalInstance] = {}
        for target, channel, scope in slots:
            for ch in self._overlapping_channels(target, channel, scope):
                if ch.goal_key is not None:
                    g = self._goals.get(ch.goal_key)
                    if g is not None and g.status == "running":
                        if g.actor == reg.actor:
                            goals_to_cancel[ch.goal_key] = g
                        else:
                            if reg.priority <= self._actors[g.actor].priority:
                                return False, []
                            goals_to_cancel[ch.goal_key] = g
                elif ch.owner is not None and ch.owner != reg.actor:
                    if reg.priority <= self._actors[ch.owner].priority:
                        return False, []
        return True, list(goals_to_cancel.values())

    def _get_or_create_channel(self, target: str, channel: str, scope: str | None) -> ChannelState:
        key = (target, channel, scope)
        ch = self._channels.get(key)
        if ch is None:
            ch = ChannelState(target=target, channel=channel, scope=scope)
            self._channels[key] = ch
        return ch

    def _is_signal_active(self, sig: SignalState, now: int) -> bool:
        if sig.revoked or sig.expired or sig.in_keep_last:
            return False
        if now >= sig.expires_at_ms:
            return False
        adef = self.action_defs[sig.action]
        if adef.mode == "absolute":
            return True
        return not _is_default_value(sig.value, adef.resolved_default())

    def _actor_has_active_signal_on_channel(self, actor: str, target: str, channel: str, now: int) -> bool:
        return any(
            s.actor == actor and s.target == target and s.channel == channel and self._is_signal_active(s, now)
            for s in self._signals.values()
        )

    def _actor_has_running_goal_on_channel(self, actor: str, target: str, channel: str) -> bool:
        for ch in self._overlapping_channels(target, channel, None):
            if ch.goal_key is not None and ch.goal_key[0] == actor:
                g = self._goals.get(ch.goal_key)
                if g is not None and g.status == "running":
                    return True
        return False

    def _other_running_goals_on_channel(self, actor: str, target: str, channel: str) -> list[GoalInstance]:
        found: dict[tuple[str, str], GoalInstance] = {}
        for ch in self._overlapping_channels(target, channel, None):
            if ch.goal_key is not None and ch.goal_key[0] != actor:
                g = self._goals.get(ch.goal_key)
                if g is not None and g.status == "running":
                    found[ch.goal_key] = g
        return list(found.values())

    def _has_blocking_scoped_goal(self, target: str, channel: str, actor: str) -> bool:
        prio = self._actors[actor].priority
        for g in self._other_running_goals_on_channel(actor, target, channel):
            if self._actors[g.actor].priority >= prio:
                return True
        return False

    def _has_higher_priority_goal_on_channel(self, target: str, channel: str, prio: int) -> bool:
        for ch in self._overlapping_channels(target, channel, None):
            if ch.goal_key is not None:
                g = self._goals.get(ch.goal_key)
                if g is not None and g.status == "running" and self._actors[g.actor].priority > prio:
                    return True
        return False

    def _cancel_actor_goals_on_channel(
        self, actor: str, target: str, channel: str, status: str, reason: str | None, result: TickResult
    ) -> None:
        seen: set[tuple[str, str]] = set()
        for ch in self._overlapping_channels(target, channel, None):
            if ch.goal_key is not None and ch.goal_key[0] == actor and ch.goal_key not in seen:
                seen.add(ch.goal_key)
                g = self._goals.get(ch.goal_key)
                if g is not None and g.status == "running":
                    self._finish_goal(g, status, reason, result)

    def _finish_goal(self, goal: GoalInstance, status: str, reason: str | None, result: TickResult) -> None:
        if goal.status in TERMINAL_GOAL_STATUSES:
            return
        goal.status = status
        goal.reason = reason
        key = (goal.actor, goal.goal_id)
        self._running_goal_starts.pop(key, None)
        for slot in goal.slots:
            ch = self._channels.get(slot)
            if ch is not None and ch.goal_key == key:
                ch.goal_key = None
                if status in ("cancelled", "interrupted") and ch.owner == goal.actor:
                    ch.owner = None
                    ch.hold_until_ms = 0
        result.goal_events.append(
            {"actor": goal.actor, "goal_id": goal.goal_id, "status": status, "reason": reason}
        )

    def _cleanup_actor_on_disconnect(self, actor: str) -> None:
        # Remove ALL stored signals for actor (including keep_last)
        for key in [k for k in self._signals if k[0] == actor]:
            self._signals.pop(key, None)
        # Clear held_values and ownership for actor
        for ch in self._channels.values():
            for act_name, (h_actor, _) in list(ch.held_values.items()):
                if h_actor == actor:
                    ch.held_values.pop(act_name, None)
            if ch.owner == actor:
                ch.owner = None
                ch.hold_until_ms = 0
        # Cancel running goals (keep dedup records intact)
        for goal in list(self._goals.values()):
            if goal.actor == actor and goal.status == "running":
                goal.status = "cancelled"
                goal.reason = "disconnected"
                self._running_goal_starts.pop((actor, goal.goal_id), None)
                for slot in goal.slots:
                    ch = self._channels.get(slot)
                    if ch is not None and ch.goal_key == (actor, goal.goal_id):
                        ch.goal_key = None

    def _apply_state_change_cleanup(self, new_state: str, result: TickResult) -> None:
        # Reset signals for actions unavailable in new_state (ignoring keep_last)
        for key, sig in list(self._signals.items()):
            adef = self.action_defs[sig.action]
            if new_state not in adef.available_in:
                self._signals.pop(key, None)
                ch = self._channels.get((sig.target, sig.channel, None))
                if ch is not None:
                    ch.held_values.pop(sig.action, None)
                    if ch.owner == sig.actor and ch.goal_key is None:
                        ch.owner = None
                        ch.hold_until_ms = 0

        if new_state in UNRECOVERABLE_STATES:
            for goal in list(self._goals.values()):
                if goal.status == "running":
                    adef = self.action_defs[goal.action]
                    if new_state not in adef.available_in:
                        self._finish_goal(goal, "cancelled", "state_changed", result)
