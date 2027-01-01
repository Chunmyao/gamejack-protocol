"""Minimal tick-level reference kernel for GameJack In protocol (v1.5 Core).

Irreducible Core:
- Three primitives: act, signal (state | delta), goal (start | cancel)
- Actor-only control subject (optional `actor` header for multiplexed gateways)
- Per-Actor zero-exception, fail-closed Exposed Controls gating (disappearing control resets state signal, never cancels goals)
- Single monotonic wall clock (leases + pure (actor, id) dedup + running-goal start_req_id idempotency + non-reusable goal_id in dedup window)
- Single FIFO inbox preserving causal order across world events and In messages
- Binary strict_seq check against current_seq before advancing tick seq (act / goal.start only)
- Per-Actor monotonic generation takeover & disconnect signal reset (never force-cancels goals)
"""

from __future__ import annotations

import copy
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable


TERMINAL_GOAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _default_monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


@dataclass
class ActionDef:
    name: str
    kind: str  # "act" | "signal" | "goal"
    mode: str | None = None  # "state" | "delta" (signal only)
    default_value: Any = None
    max_ttl_ms: int = 5000
    strict_seq: bool = False
    value_type: str | None = None  # optional validator hint: "number" | "bool" | "vec2" | "vec3"

    def resolved_default(self) -> Any:
        if self.default_value is not None:
            return copy.deepcopy(self.default_value)
        if self.value_type == "bool":
            return False
        if self.value_type == "vec2":
            return [0.0, 0.0]
        if self.value_type == "vec3":
            return [0.0, 0.0, 0.0]
        return 0.0


@dataclass
class GoalInstance:
    actor: str
    goal_id: str
    action: str
    params: dict[str, Any]
    start_req_id: str = ""
    status: str = "running"
    reason: str | None = None


@dataclass
class SignalState:
    actor: str
    action: str
    value: Any
    expires_at_ms: int
    expired: bool = False


@dataclass
class TickResult:
    seq: int
    acks: list[dict[str, Any]] = field(default_factory=list)
    goal_events: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    applied_deltas: dict[tuple[str, str], list[Any]] = field(default_factory=dict)
    applied_acts: list[dict[str, Any]] = field(default_factory=list)
    disconnected_actors: list[str] = field(default_factory=list)


def _is_finite_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _validate_signal_value(adef: ActionDef, val: Any) -> tuple[Any, str | None]:
    vtype = adef.value_type
    if vtype == "bool":
        return (val, None) if isinstance(val, bool) else (None, "invalid_params")
    if vtype == "number":
        return (float(val), None) if _is_finite_number(val) else (None, "invalid_params")
    if vtype in ("vec2", "vec3"):
        expected = 2 if vtype == "vec2" else 3
        if not isinstance(val, list) or len(val) != expected or not all(_is_finite_number(x) for x in val):
            return None, "invalid_params"
        return [float(x) for x in val], None
    # Unspecified value_type: still enforce protocol primitive types (bool | finite number | finite number[])
    if isinstance(val, bool):
        return val, None
    if _is_finite_number(val):
        return float(val), None
    if isinstance(val, list) and val and all(_is_finite_number(x) for x in val):
        return [float(x) for x in val], None
    return None, "invalid_params"


class InProcessor:
    """Minimal tick-level reference kernel for GameJack In protocol (v1.5 Core)."""

    def __init__(
        self,
        action_defs: dict[str, ActionDef],
        clock_ms: Callable[[], int] | None = None,
        *,
        dedup_ttl_ms: int = 60_000,
        dedup_max_entries: int = 1000,
    ) -> None:
        self.action_defs = dict(action_defs)
        self._clock_ms = clock_ms if clock_ms is not None else _default_monotonic_ms
        self.dedup_ttl_ms = dedup_ttl_ms
        self.dedup_max_entries = dedup_max_entries

        self.current_seq: int = 0
        # Fail-closed by default: absent actor entry means empty set (no actions exposed)
        self._exposed: dict[str, set[str]] = {}

        self._conn_gen: dict[str, int] = {}
        self._conn_actors: dict[str, list[str]] = {}
        self._actor_conn: dict[str, tuple[str, int]] = {}
        self._actor_gen: dict[str, int] = {}

        # Unified FIFO inbox preserving exact arrival order across world events & In messages
        self._inbox: list[tuple[str, Any]] = []

        # actor -> req_id -> (cached_ack, goal_ref_if_start, timestamp_ms)
        self._dedup: dict[str, OrderedDict[str, tuple[dict[str, Any], GoalInstance | None, int]]] = {}
        self._active_goals: dict[tuple[str, str], GoalInstance] = {}
        self._terminal_goals: dict[str, OrderedDict[str, tuple[GoalInstance, int]]] = {}
        self._signals: dict[tuple[str, str], SignalState] = {}

    # ------------------------------------------------------------------
    # Queued world & network entrypoints (consumed in strict FIFO order on sim tick)
    # ------------------------------------------------------------------

    def register_connection(
        self,
        connection_id: str,
        connection_gen: int,
        actors: Iterable[str],
    ) -> None:
        actor_list = list(actors)
        if not actor_list or any(not isinstance(a, str) or not a for a in actor_list):
            raise ValueError("actors must be a non-empty iterable of non-empty actor IDs")
        self._inbox.append(("register", (connection_id, connection_gen, actor_list)))

    def disconnect(self, connection_id: str, connection_gen: int) -> None:
        self._inbox.append(("disconnect", (connection_id, connection_gen)))

    def set_exposed_actions(self, actor: str, actions: Iterable[str]) -> None:
        """Publish currently controllable actions for an Actor (fail-closed; pass empty iterable to block all)."""
        self._inbox.append(("exposed", (actor, set(actions))))

    def complete_goal(
        self,
        actor: str,
        goal_id: str,
        status: str = "succeeded",
        reason: str | None = None,
    ) -> None:
        """Settle a running Goal from game logic (succeeded, failed, or cancelled)."""
        if status not in TERMINAL_GOAL_STATUSES:
            raise ValueError(f"Invalid terminal goal status {status!r}")
        if reason is not None and (not isinstance(reason, str) or not _SNAKE_CASE_RE.match(reason)):
            raise ValueError(f"Invalid snake_case reason {reason!r}")
        self._inbox.append(("complete_goal", (actor, goal_id, status, reason)))

    def enqueue(self, connection_id: str, msg: dict[str, Any]) -> None:
        self._inbox.append(("msg", (connection_id, copy.deepcopy(msg))))

    # ------------------------------------------------------------------
    # Inspection helpers
    # ------------------------------------------------------------------

    def get_goal(self, actor: str, goal_id: str) -> GoalInstance | None:
        active = self._active_goals.get((actor, goal_id))
        if active is not None:
            return active
        self._evict_terminal_goals(actor, self._clock_ms())
        entry = self._terminal_goals.get(actor, {}).get(goal_id)
        return entry[0] if entry is not None else None

    def get_effective_signal(self, actor: str, action: str) -> Any:
        adef = self.action_defs[action]
        if adef.mode == "delta":
            return adef.resolved_default()
        sig = self._signals.get((actor, action))
        if sig is not None and not sig.expired:
            return copy.deepcopy(sig.value)
        return adef.resolved_default()

    # ------------------------------------------------------------------
    # Main simulation tick
    # ------------------------------------------------------------------

    def tick(self) -> TickResult:
        now = self._clock_ms()
        # Validate strict_seq against the frame seq clients actually observed BEFORE advancing
        decision_seq = self.current_seq
        result = TickResult(seq=decision_seq)

        # 1. Expire state signals on wall clock before consuming new arrivals
        for sig in list(self._signals.values()):
            if not sig.expired and now >= sig.expires_at_ms:
                sig.expired = True
                sig.value = self.action_defs[sig.action].resolved_default()

        # 2. Consume unified FIFO inbox strictly in arrival order
        pending = self._inbox
        self._inbox = []
        for kind, payload in pending:
            if kind == "register":
                self._apply_register(*payload, result=result)
            elif kind == "disconnect":
                self._apply_disconnect(*payload, result=result)
            elif kind == "exposed":
                actor, actions = payload
                self._apply_exposed(actor, actions)
            elif kind == "complete_goal":
                actor, goal_id, status, reason = payload
                goal = self._active_goals.get((actor, goal_id))
                if goal is not None:
                    self._finish_goal(goal, status, reason, result, now)
            elif kind == "msg":
                conn_id, msg = payload
                mtype = msg.get("type")
                if mtype == "signal":
                    self._handle_signal(conn_id, msg, now, result)
                elif mtype == "act":
                    self._handle_act(conn_id, msg, now, decision_seq, result)
                elif mtype in ("goal.start", "goal.cancel"):
                    self._handle_goal(conn_id, msg, now, decision_seq, result)
                else:
                    result.acks.append({"id": msg.get("id"), "ok": False, "code": "malformed"})

        # 3. Advance state seq after settling this tick
        self.current_seq += 1
        result.seq = self.current_seq
        return result

    # ------------------------------------------------------------------
    # Message handlers
    # ------------------------------------------------------------------

    def _handle_signal(self, conn_id: str, msg: dict[str, Any], now: int, result: TickResult) -> None:
        actor, err = self._resolve_actor(conn_id, msg)
        if err or actor is None:
            result.warnings.append({"code": err or "actor_unauthorized", "action": msg.get("action")})
            return

        action = msg.get("action")
        if not isinstance(action, str) or not action:
            result.warnings.append({"code": "malformed", "action": action})
            return
        if action not in self.action_defs:
            result.warnings.append({"code": "unknown_action", "action": action})
            return
        adef = self.action_defs[action]
        if adef.kind != "signal" or adef.mode not in ("state", "delta"):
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

        norm_val: Any = None
        if not is_revoke:
            if "value" not in msg:
                result.warnings.append({"code": "malformed", "action": action})
                return
            norm_val, val_err = _validate_signal_value(adef, msg["value"])
            if val_err is not None:
                result.warnings.append({"code": val_err, "action": action})
                return

        # Zero-exception, fail-closed Exposed Controls gate (applies to explicit revoke too)
        if not self._is_exposed(actor, action):
            return

        if is_revoke:
            sig = self._signals.get((actor, action))
            if sig is not None:
                sig.expired = True
                sig.value = adef.resolved_default()
            return

        if adef.mode == "delta":
            # Same-tick deltas must all be preserved in arrival order, never overwritten
            result.applied_deltas.setdefault((actor, action), []).append(norm_val)
            return

        self._signals[(actor, action)] = SignalState(
            actor=actor,
            action=action,
            value=copy.deepcopy(norm_val),
            expires_at_ms=now + min(ttl_ms, adef.max_ttl_ms),
            expired=False,
        )

    def _handle_act(
        self, conn_id: str, msg: dict[str, Any], now: int, decision_seq: int, result: TickResult
    ) -> None:
        req_id = msg.get("id")
        action = msg.get("action")
        if not isinstance(req_id, str) or not req_id or not isinstance(action, str) or not action:
            result.acks.append({"id": req_id, "ok": False, "code": "malformed"})
            return
        actor, err = self._resolve_actor(conn_id, msg)
        if err or actor is None:
            result.acks.append({"id": req_id, "ok": False, "code": err or "actor_unauthorized"})
            return

        cached = self._dedup_lookup(actor, req_id, now)
        if cached is not None:
            result.acks.append(cached)
            return

        if action not in self.action_defs:
            result.acks.append({"id": req_id, "ok": False, "code": "unknown_action"})
            return
        adef = self.action_defs[action]
        if adef.kind != "act":
            result.acks.append({"id": req_id, "ok": False, "code": "invalid_params"})
            return
        params, params_err = self._parse_params(msg)
        if params_err:
            result.acks.append({"id": req_id, "ok": False, "code": params_err})
            return
        if not self._is_exposed(actor, action):
            result.acks.append({"id": req_id, "ok": False, "code": "not_controllable"})
            return
        seq_err = self._check_seq(adef, msg.get("state_seq"), decision_seq)
        if seq_err:
            result.acks.append({"id": req_id, "ok": False, "code": seq_err})
            return

        result.applied_acts.append({"actor": actor, "action": action, "params": copy.deepcopy(params)})
        self._cache_ok(actor, req_id, {"id": req_id, "ok": True}, None, now, result)

    def _handle_goal(
        self, conn_id: str, msg: dict[str, Any], now: int, decision_seq: int, result: TickResult
    ) -> None:
        mtype = msg["type"]
        req_id = msg.get("id")
        goal_id = msg.get("goal_id")
        if not isinstance(req_id, str) or not req_id or not isinstance(goal_id, str) or not goal_id:
            result.acks.append({"id": req_id, "ok": False, "code": "malformed"})
            return
        action = msg.get("action")
        if mtype == "goal.start" and (not isinstance(action, str) or not action):
            result.acks.append({"id": req_id, "ok": False, "code": "malformed"})
            return
        actor, err = self._resolve_actor(conn_id, msg)
        if err or actor is None:
            result.acks.append({"id": req_id, "ok": False, "code": err or "actor_unauthorized"})
            return

        cached = self._dedup_lookup(actor, req_id, now)
        if cached is not None:
            result.acks.append(cached)
            return

        if mtype == "goal.start":
            # Long-running goal idempotency: survives dedup_ttl_ms eviction via start_req_id
            active = self._active_goals.get((actor, goal_id))
            if active is not None:
                if active.start_req_id == req_id:
                    ack = {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": active.status}
                    self._cache_ok(actor, req_id, ack, active, now, result)
                else:
                    result.acks.append({"id": req_id, "ok": False, "code": "id_conflict"})
                return

            self._evict_terminal_goals(actor, now)
            term_entry = self._terminal_goals.get(actor, {}).get(goal_id)
            if term_entry is not None:
                term_goal = term_entry[0]
                if term_goal.start_req_id == req_id:
                    ack = {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": term_goal.status}
                    if term_goal.reason is not None:
                        ack["reason"] = term_goal.reason
                    self._cache_ok(actor, req_id, ack, term_goal, now, result)
                else:
                    result.acks.append({"id": req_id, "ok": False, "code": "id_conflict"})
                return

            assert isinstance(action, str)
            if action not in self.action_defs:
                result.acks.append({"id": req_id, "ok": False, "code": "unknown_action"})
                return
            adef = self.action_defs[action]
            if adef.kind != "goal":
                result.acks.append({"id": req_id, "ok": False, "code": "invalid_params"})
                return
            params, params_err = self._parse_params(msg)
            if params_err:
                result.acks.append({"id": req_id, "ok": False, "code": params_err})
                return
            if not self._is_exposed(actor, action):
                result.acks.append({"id": req_id, "ok": False, "code": "not_controllable"})
                return
            seq_err = self._check_seq(adef, msg.get("state_seq"), decision_seq)
            if seq_err:
                result.acks.append({"id": req_id, "ok": False, "code": seq_err})
                return

            goal = GoalInstance(
                actor=actor,
                goal_id=goal_id,
                action=action,
                params=copy.deepcopy(params),
                start_req_id=req_id,
            )
            self._active_goals[(actor, goal_id)] = goal
            ack = {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "running"}
            self._cache_ok(actor, req_id, ack, goal, now, result)
            return

        # goal.cancel (never checks state_seq; running goals still obey Exposed Controls)
        goal = self.get_goal(actor, goal_id)
        if goal is None:
            # noop has no side effect and MUST NOT poison the dedup cache
            result.acks.append({"id": req_id, "ok": True, "code": "noop"})
            return
        if goal.status in TERMINAL_GOAL_STATUSES:
            term_ack: dict[str, Any] = {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": goal.status}
            if goal.reason is not None:
                term_ack["reason"] = goal.reason
            self._cache_ok(actor, req_id, term_ack, None, now, result)
            return
        if not self._is_exposed(actor, goal.action):
            result.acks.append({"id": req_id, "ok": False, "code": "not_controllable"})
            return
        self._finish_goal(goal, "cancelled", None, result, now)
        self._cache_ok(
            actor, req_id, {"id": req_id, "ok": True, "goal_id": goal_id, "goal_status": "cancelled"}, None, now, result
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_exposed(self, actor: str, action: str) -> bool:
        return action in self._exposed.get(actor, ())

    def _resolve_actor(self, conn_id: str, msg: dict[str, Any]) -> tuple[str | None, str | None]:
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
        if self._actor_conn.get(actor) != (conn_id, self._conn_gen.get(conn_id)):
            return None, "actor_unauthorized"
        return actor, None

    def _parse_params(self, msg: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        raw = msg.get("params")
        if raw is None:
            return {}, None
        return (raw, None) if isinstance(raw, dict) else ({}, "invalid_params")

    def _check_seq(self, adef: ActionDef, state_seq: Any, decision_seq: int) -> str | None:
        if state_seq is not None and (not isinstance(state_seq, int) or isinstance(state_seq, bool) or state_seq < 0):
            return "invalid_params"
        if adef.strict_seq:
            if state_seq is None or state_seq != decision_seq:
                return "seq_stale"
        return None

    def _dedup_lookup(self, actor: str, req_id: str, now: int) -> dict[str, Any] | None:
        self._evict_dedup(actor, now)
        table = self._dedup.get(actor)
        if table is None or req_id not in table:
            return None
        stored_ack, goal_ref, _ = table[req_id]
        ack = copy.deepcopy(stored_ack)
        if goal_ref is not None:
            ack["goal_status"] = goal_ref.status
            if goal_ref.reason is not None:
                ack["reason"] = goal_ref.reason
            else:
                ack.pop("reason", None)
        return ack

    def _cache_ok(
        self,
        actor: str,
        req_id: str,
        ack: dict[str, Any],
        goal_ref: GoalInstance | None,
        now: int,
        result: TickResult,
    ) -> None:
        table = self._dedup.setdefault(actor, OrderedDict())
        table[req_id] = (copy.deepcopy(ack), goal_ref, now)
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

    def _finish_goal(
        self, goal: GoalInstance, status: str, reason: str | None, result: TickResult, now: int
    ) -> None:
        if goal.status in TERMINAL_GOAL_STATUSES:
            return
        goal.status = status
        goal.reason = reason
        self._active_goals.pop((goal.actor, goal.goal_id), None)
        term_table = self._terminal_goals.setdefault(goal.actor, OrderedDict())
        term_table[goal.goal_id] = (goal, now)
        term_table.move_to_end(goal.goal_id)
        self._evict_terminal_goals(goal.actor, now)
        result.goal_events.append({"actor": goal.actor, "goal_id": goal.goal_id, "status": status, "reason": reason})

    def _reset_actor_signals_on_disconnect(self, actor: str, result: TickResult) -> None:
        for key in [k for k in self._signals if k[0] == actor]:
            self._signals.pop(key, None)
        result.disconnected_actors.append(actor)

    def _apply_register(
        self,
        connection_id: str,
        connection_gen: int,
        actors: list[str],
        *,
        result: TickResult,
    ) -> None:
        existing_conn_gen = self._conn_gen.get(connection_id)
        if existing_conn_gen is not None and connection_gen < existing_conn_gen:
            return

        # Clean up actors dropped from this connection when its registration list shrinks
        new_actor_set = set(actors)
        old_conn_actors = self._conn_actors.get(connection_id, [])
        for old_actor in old_conn_actors:
            if old_actor not in new_actor_set and self._actor_conn.get(old_actor) == (
                connection_id,
                existing_conn_gen,
            ):
                self._actor_conn.pop(old_actor, None)
                self._reset_actor_signals_on_disconnect(old_actor, result)

        # Enforce strictly monotonic per-actor generation across connections
        accepted_actors: list[str] = []
        for actor in actors:
            prev_actor_gen = self._actor_gen.get(actor)
            prev_binding = self._actor_conn.get(actor)
            if prev_actor_gen is not None and connection_gen <= prev_actor_gen:
                # Allow idempotent re-registration on the exact same (connection_id, connection_gen)
                if prev_binding == (connection_id, connection_gen):
                    accepted_actors.append(actor)
                continue
            self._actor_gen[actor] = connection_gen
            self._actor_conn[actor] = (connection_id, connection_gen)
            accepted_actors.append(actor)

        if accepted_actors:
            self._conn_gen[connection_id] = connection_gen
            self._conn_actors[connection_id] = accepted_actors

    def _apply_disconnect(
        self, connection_id: str, connection_gen: int, *, result: TickResult
    ) -> None:
        if self._conn_gen.get(connection_id) != connection_gen:
            return
        actors = list(self._conn_actors.pop(connection_id, []))
        self._conn_gen.pop(connection_id, None)
        for actor in actors:
            if self._actor_conn.get(actor) != (connection_id, connection_gen):
                continue
            self._actor_conn.pop(actor, None)
            self._reset_actor_signals_on_disconnect(actor, result)

    def _apply_exposed(self, actor: str, actions: set[str]) -> None:
        self._exposed[actor] = actions
        for key, sig in list(self._signals.items()):
            if sig.actor == actor and sig.action not in actions:
                self._signals.pop(key, None)
