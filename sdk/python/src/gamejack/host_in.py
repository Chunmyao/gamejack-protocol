"""GameJack In kernel (`GameJackInHost`).

Implements:
- GJ API (In + shared seam): register_actions, declare_actors, set_exposed, tick,
  poll_actor_events, poll_acts, get_signal_state, is_just_pressed, is_just_released,
  consume_deltas, reset_signal, poll_goal_starts, poll_goal_cancels, emit_ack,
  complete_goal, emit_frame
- Backend API (Input + Actor lifecycle): network (Agent Backend) and local device
  (Gamepad Backend) unified FIFO inbox, exposure gating, restricted JSON Schema
  parameter validation, per-actor current_seq, dedup/idempotency, boolean hold
  zeroing, and error recovery payloads per GameJack Protocol.
"""

from __future__ import annotations

import copy
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .out_pipeline import (
    RESERVED_ACTOR_NAMES,
    OutboundRecord,
    OutPipeline,
    validate_exposed_name,
    validate_omniscient_state,
    validate_player_state,
)
from .params import validate_params_schema_def, validate_params_value
from .types import (
    TERMINAL_GOAL_STATUSES,
    ActCommand,
    ActionDef,
    ActorEvent,
    ActorSpec,
    ExposedState,
    GoalCancelCommand,
    GoalInstance,
    GoalStartCommand,
    LocalBackendCallback,
    ReleasePolicy,
    SpectatorView,
    ThoughtMessage,
)

_VALID_VALUE_TYPES = frozenset({"number", "bool", "vec2", "vec3"})


def _default_clock_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _is_finite_number(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return abs(v) <= 10**308
    if isinstance(v, float):
        return math.isfinite(v)
    return False


def _validate_signal_value(adef: ActionDef, val: Any) -> tuple[Any, str | None]:
    vtype = adef.value_type
    if vtype == "bool":
        return (val, None) if isinstance(val, bool) else (None, "expected boolean")
    if vtype == "number":
        return (float(val), None) if _is_finite_number(val) else (None, "expected finite number")
    if vtype in ("vec2", "vec3"):
        expected_len = 2 if vtype == "vec2" else 3
        if (
            not isinstance(val, list)
            or len(val) != expected_len
            or not all(_is_finite_number(x) for x in val)
        ):
            return None, f"expected {vtype} array of {expected_len} finite numbers"
        return [float(x) for x in val], None
    # Unspecified value_type: accept bool, finite number, or non-empty list of finite numbers
    if isinstance(val, bool):
        return val, None
    if _is_finite_number(val):
        return float(val), None
    if isinstance(val, list) and len(val) > 0 and all(_is_finite_number(x) for x in val):
        return [float(x) for x in val], None
    return None, "expected bool, finite number, or array of finite numbers"


def _parse_action_def(name: str, raw: dict[str, Any]) -> ActionDef:
    if not isinstance(name, str) or not name:
        raise ValueError("action name must be a non-empty string")
    if not isinstance(raw, dict):
        raise ValueError(f"action_defs[{name!r}] must be an object")

    kind = raw.get("kind")
    if kind not in ("act", "signal", "goal"):
        raise ValueError(f"action_defs[{name!r}].kind must be 'act', 'signal', or 'goal'")

    description = raw.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"action_defs[{name!r}].description must be a non-empty string")

    destructive = raw.get("destructive", False)
    if not isinstance(destructive, bool):
        raise ValueError(f"action_defs[{name!r}].destructive must be a boolean")

    strict_seq = raw.get("strict_seq", False)
    if not isinstance(strict_seq, bool):
        raise ValueError(f"action_defs[{name!r}].strict_seq must be a boolean")

    if kind in ("act", "goal"):
        if "params" not in raw:
            raise ValueError(f"action_defs[{name!r}] ({kind}) must define 'params'")
        validate_params_schema_def(raw["params"], path="params")
        return ActionDef(
            name=name,
            kind=kind,
            description=description,
            params=copy.deepcopy(raw["params"]),
            destructive=destructive,
            strict_seq=strict_seq,
        )

    # kind == "signal"
    if "params" in raw:
        raise ValueError(f"action_defs[{name!r}] (signal) must not define 'params'")

    mode = raw.get("mode")
    if mode not in ("state", "delta"):
        raise ValueError(f"action_defs[{name!r}].mode must be 'state' or 'delta'")

    value_type = raw.get("value_type")
    if value_type is not None and value_type not in _VALID_VALUE_TYPES:
        raise ValueError(f"action_defs[{name!r}].value_type must be one of {sorted(_VALID_VALUE_TYPES)}")

    has_default = "default" in raw
    default_val = raw.get("default")
    if mode == "state":
        if not has_default and value_type is None:
            raise ValueError(f"action_defs[{name!r}] (state signal) must define 'default' or 'value_type'")
        if has_default and (value_type == "bool" or isinstance(default_val, bool)) and default_val is not False:
            raise ValueError(f"action_defs[{name!r}] (bool hold signal) default must be False")
        if has_default:
            probe = ActionDef(
                name=name,
                kind="signal",
                description=description,
                mode="state",
                value_type=value_type,
            )
            _, err = _validate_signal_value(probe, default_val)
            if err is not None:
                raise ValueError(f"action_defs[{name!r}].default invalid: {err}")

    max_ttl_ms = raw.get("max_ttl_ms", 5000)
    if not isinstance(max_ttl_ms, int) or isinstance(max_ttl_ms, bool) or max_ttl_ms <= 0:
        raise ValueError(f"action_defs[{name!r}].max_ttl_ms must be a positive integer")

    return ActionDef(
        name=name,
        kind="signal",
        description=description,
        destructive=destructive,
        mode=mode,
        default_value=copy.deepcopy(default_val) if has_default else None,
        max_ttl_ms=max_ttl_ms,
        strict_seq=False,
        value_type=value_type,
    )


@dataclass
class _SignalRuntime:
    value: Any
    expires_at_ms: int | None = None  # None for local physical device (no lease)


@dataclass
class _InFlightRequest:
    req_id: str
    conn_id: str | None
    kind: str  # "act" | "goal.start" | "goal.cancel"
    goal_id: str | None = None


@dataclass
class _ActorSlot:
    spec: ActorSpec
    current_seq: int = 0
    exposed: ExposedState = field(default_factory=lambda: ExposedState("waiting", ()))
    deadline_at_ms: int | None = None
    retired: bool = False
    network_conn_id: str | None = None
    local_backend: LocalBackendCallback | None = None
    action_defs_override: dict[str, ActionDef] | None = None
    signals: dict[str, _SignalRuntime] = field(default_factory=dict)
    prev_bool_signals: dict[str, bool] = field(default_factory=dict)
    cur_bool_signals: dict[str, bool] = field(default_factory=dict)
    deltas: dict[str, list[Any]] = field(default_factory=dict)
    pending_acts: list[ActCommand] = field(default_factory=list)
    pending_goal_starts: list[GoalStartCommand] = field(default_factory=list)
    pending_goal_cancels: list[GoalCancelCommand] = field(default_factory=list)
    dedup: OrderedDict[str, tuple[int, dict[str, Any]]] = field(default_factory=OrderedDict)
    in_flight: dict[str, _InFlightRequest] = field(default_factory=dict)
    pending_goals: dict[str, GoalInstance] = field(default_factory=dict)
    active_goals: dict[str, GoalInstance] = field(default_factory=dict)
    finished_goals: OrderedDict[str, GoalInstance] = field(default_factory=OrderedDict)


class GameJackInHost:
    """GameJack In/Out host unifying GJ API, Agent Backend, and Local Device Backend."""

    def __init__(
        self,
        *,
        clock_ms: Callable[[], int] = _default_clock_ms,
        dedup_window_ms: int = 60_000,
        dedup_max_entries: int = 1000,
        warn_window_ms: int = 1000,
        max_warn_windows: int = 256,
        on_outbound: Callable[[str | None, dict[str, Any]], None] | None = None,
        allow_thoughts: bool = False,
        max_thought_length: int = 4096,
        max_thoughts_buffer: int = 1000,
        max_omniscient_queue: int = 4096,
        max_post_match_thoughts: int = 4096,
        allow_dynamic_actions: bool = False,
        allow_handoff: bool = False,
        omniscient_release_policy: ReleasePolicy = "live",
        omniscient_delay_ms: int = 0,
        max_inbox_size: int = 4096,
        max_actor_events: int = 4096,
        max_in_flight_per_actor: int = 256,
        max_active_goals_per_actor: int = 256,
        max_id_length: int = 128,
        max_non_frames_per_actor: int = 1024,
    ) -> None:
        if not isinstance(max_thought_length, int) or isinstance(max_thought_length, bool) or max_thought_length <= 0:
            raise ValueError("max_thought_length must be a positive integer")
        for label, val in (
            ("max_thoughts_buffer", max_thoughts_buffer),
            ("max_omniscient_queue", max_omniscient_queue),
            ("max_post_match_thoughts", max_post_match_thoughts),
            ("max_inbox_size", max_inbox_size),
            ("max_actor_events", max_actor_events),
            ("max_in_flight_per_actor", max_in_flight_per_actor),
            ("max_active_goals_per_actor", max_active_goals_per_actor),
            ("max_id_length", max_id_length),
            ("max_non_frames_per_actor", max_non_frames_per_actor),
        ):
            if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
                raise ValueError(f"{label} must be a positive integer")
        if omniscient_release_policy not in ("live", "delayed", "post_match"):
            raise ValueError(
                f"omniscient_release_policy must be 'live', 'delayed', or 'post_match', got {omniscient_release_policy!r}"
            )
        if not isinstance(omniscient_delay_ms, int) or isinstance(omniscient_delay_ms, bool) or omniscient_delay_ms < 0:
            raise ValueError("omniscient_delay_ms must be a non-negative integer")
        if omniscient_release_policy == "delayed" and omniscient_delay_ms <= 0:
            raise ValueError("omniscient_delay_ms must be positive when omniscient_release_policy='delayed'")

        self._clock_ms = clock_ms
        self._dedup_window_ms = dedup_window_ms
        self._dedup_max_entries = dedup_max_entries
        self._on_outbound = on_outbound
        self._allow_thoughts = bool(allow_thoughts)
        self._max_thought_length = max_thought_length
        self._allow_dynamic_actions = bool(allow_dynamic_actions)
        self._allow_handoff = bool(allow_handoff)
        self._omniscient_release_policy: ReleasePolicy = omniscient_release_policy
        self._omniscient_delay_ms: int = omniscient_delay_ms if omniscient_release_policy == "delayed" else 0
        self._max_inbox_size = max_inbox_size
        self._max_in_flight_per_actor = max_in_flight_per_actor
        self._max_active_goals_per_actor = max_active_goals_per_actor
        self._max_id_length = max_id_length

        self._action_defs: dict[str, ActionDef] = {}
        self._slots: dict[str, _ActorSlot] = {}
        self._conn_actors: dict[str, list[str]] = {}
        self._inbox: deque[tuple[str, tuple[Any, ...]]] = deque()
        self._actor_events: deque[ActorEvent] = deque(maxlen=max_actor_events)
        self._thoughts: deque[ThoughtMessage] = deque(maxlen=max_thoughts_buffer)
        self._out = OutPipeline(
            warn_window_ms=warn_window_ms,
            max_warn_windows=max_warn_windows,
            max_omniscient_events=max_omniscient_queue + 16,
            max_non_frames_per_actor=max_non_frames_per_actor,
        )
        self._spectator_conns: set[str] = set()
        self._spectator_seq: int = 0
        self._last_spectator_frame: dict[str, Any] | None = None
        self._omniscient_conns: set[str] = set()
        self._omniscient_seq: int = 0
        self._last_released_omniscient_frame: dict[str, Any] | None = None
        self._omniscient_unlocked: bool = omniscient_release_policy != "post_match"
        self._omniscient_frame_queue: deque[tuple[int, dict[str, Any]]] = deque(maxlen=max_omniscient_queue)
        self._omniscient_thought_queue: deque[tuple[int, dict[str, Any]]] = deque(maxlen=max_omniscient_queue)
        self._post_match_omniscient_frame: dict[str, Any] | None = None
        self._post_match_thoughts: deque[dict[str, Any]] = deque(maxlen=max_post_match_thoughts)
        self._dropped_omniscient_frames: int = 0
        self._dropped_omniscient_thoughts: int = 0
        self._dropped_post_match_thoughts: int = 0
        self._lock = threading.RLock()

    # ── Read-only inspection helpers ──────────────────────────────────────

    def _exposed_wire(self, slot: _ActorSlot) -> dict[str, Any]:
        exposed_wire = slot.exposed.to_wire()
        if slot.deadline_at_ms is not None:
            remaining = max(0, slot.deadline_at_ms - self._clock_ms())
            if remaining > 0:
                exposed_wire["deadline_ms"] = remaining
            else:
                exposed_wire.pop("deadline_ms", None)
        return exposed_wire

    def _actor_action_defs(self, slot: _ActorSlot) -> dict[str, ActionDef]:
        return slot.action_defs_override if slot.action_defs_override is not None else self._action_defs

    @property
    def allow_thoughts(self) -> bool:
        return self._allow_thoughts

    @property
    def max_thought_length(self) -> int:
        return self._max_thought_length

    @property
    def allow_dynamic_actions(self) -> bool:
        return self._allow_dynamic_actions

    @property
    def allow_handoff(self) -> bool:
        return self._allow_handoff

    def spectator_view(self, *, omniscient: bool) -> SpectatorView:
        if omniscient:
            return SpectatorView(
                mode="omniscient",
                release_policy=self._omniscient_release_policy,
                delay_ms=self._omniscient_delay_ms,
            )
        return SpectatorView(mode="public", release_policy="live", delay_ms=0)

    @property
    def action_defs_wire(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {name: adef.to_wire() for name, adef in self._action_defs.items()}

    def get_actor_action_defs_wire(self, actor: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            slot = self._require_slot(actor)
            return {name: adef.to_wire() for name, adef in self._actor_action_defs(slot).items()}

    def get_current_seq(self, actor: str) -> int:
        with self._lock:
            return self._require_slot(actor).current_seq

    def get_exposed(self, actor: str) -> ExposedState:
        with self._lock:
            return self._require_slot(actor).exposed

    def get_goal(self, actor: str, goal_id: str) -> GoalInstance | None:
        with self._lock:
            slot = self._require_slot(actor)
            return (
                slot.active_goals.get(goal_id)
                or slot.pending_goals.get(goal_id)
                or slot.finished_goals.get(goal_id)
            )

    def get_actor_snapshot(self, actor: str) -> dict[str, Any]:
        """Return actor snapshot suitable for `joined.actors[]` (without `token`)."""
        with self._lock:
            slot = self._require_slot(actor)
            snap: dict[str, Any] = {
                "actor": actor,
                "current_seq": slot.current_seq,
                "exposed": self._exposed_wire(slot),
                "goals": [g.to_wire() for g in slot.active_goals.values()],
                "finished_goals": [g.to_wire() for g in slot.finished_goals.values()],
            }
            if slot.action_defs_override is not None:
                snap["action_defs"] = {name: adef.to_wire() for name, adef in slot.action_defs_override.items()}
            return snap

    def list_declared_agent_actors(self) -> list[str]:
        """Return non-retired declared actors accepting agent/network backends."""
        with self._lock:
            return [
                name
                for name, slot in self._slots.items()
                if not slot.retired and slot.spec.allowed_backends in ("agent", "any")
            ]

    def is_actor_retired(self, actor: str) -> bool:
        with self._lock:
            return self._require_slot(actor).retired

    def drain_outbound(self, *, force_warns: bool = False) -> list[OutboundRecord]:
        with self._lock:
            flushed = self._out.flush(self._clock_ms(), force_warns=force_warns)
            cb = self._on_outbound
        if cb is not None:
            for rec in flushed:
                cb(rec.conn_id, rec.message)
        return flushed

    # ── GJ API: Lifecycle & Registration ──────────────────────────────────

    def register_actions(self, action_defs: dict[str, dict[str, Any]]) -> None:
        with self._lock:
            parsed: dict[str, ActionDef] = {}
            for name, raw in action_defs.items():
                parsed[name] = _parse_action_def(name, raw)
            prev_defs = self._action_defs
            self._action_defs = parsed
            # Sync slots that inherit base action_defs (prune removed/redefined/destructive actions)
            for slot in self._slots.values():
                if slot.action_defs_override is not None:
                    continue
                removed_or_invalid = {
                    name
                    for name, old_def in prev_defs.items()
                    if name not in parsed
                    or parsed[name].destructive
                    or parsed[name].kind != old_def.kind
                    or (
                        old_def.kind == "signal"
                        and (
                            parsed[name].mode != old_def.mode
                            or parsed[name].value_type != old_def.value_type
                        )
                    )
                }
                if removed_or_invalid:
                    for act_name in removed_or_invalid:
                        old_def = prev_defs.get(act_name)
                        if old_def is not None and old_def.kind == "signal" and old_def.mode == "state":
                            self._zero_signal(slot, act_name, suppress_release_edge=True)
                        if act_name not in parsed or parsed[act_name].kind != "signal" or parsed[act_name].value_type != "bool":
                            slot.prev_bool_signals.pop(act_name, None)
                            slot.cur_bool_signals.pop(act_name, None)
                    filtered = tuple(a for a in slot.exposed.actions if a not in removed_or_invalid)
                    if filtered != slot.exposed.actions:
                        slot.exposed = ExposedState(
                            name=slot.exposed.name,
                            actions=filtered,
                            deadline_ms=slot.exposed.deadline_ms,
                        )
                        slot.current_seq += 1
                for name, adef in self._action_defs.items():
                    if adef.kind == "signal" and adef.mode == "state" and adef.value_type == "bool":
                        slot.prev_bool_signals.setdefault(name, False)
                        slot.cur_bool_signals.setdefault(name, False)

    def declare_actors(self, actor_specs: Sequence[ActorSpec]) -> None:
        with self._lock:
            for spec in actor_specs:
                if not isinstance(spec.actor, str) or not spec.actor:
                    raise ValueError("Actor name must be a non-empty string")
                if spec.actor in RESERVED_ACTOR_NAMES:
                    raise ValueError(f"Actor name {spec.actor!r} is reserved by protocol")
                if spec.actor in self._slots:
                    raise ValueError(f"Actor {spec.actor!r} already declared")
                slot = _ActorSlot(spec=spec)
                for name, adef in self._action_defs.items():
                    if adef.kind == "signal" and adef.mode == "state" and adef.value_type == "bool":
                        slot.prev_bool_signals[name] = False
                        slot.cur_bool_signals[name] = False
                self._slots[spec.actor] = slot

    # ── GJ API: Exposure Gate (shared In/Out seam) ────────────────────────

    def set_exposed(
        self,
        actor: str,
        name: str,
        actions: Sequence[str],
        deadline_ms: int | None = None,
        *,
        allow_destructive: bool = False,
    ) -> int:
        """Update an actor's exposed gate.

        - Destructive actions are rejected unless `allow_destructive=True` (Spec 6.2 & 7.6).
        - Any `state` signal removed from `actions` is zeroed immediately (Spec 7.6).
        - Advances `current_seq` when `name`, `actions`, or `deadline_ms` changes (Spec 7.8).
        """
        with self._lock:
            slot = self._require_slot(actor)
            validate_exposed_name(name)
            if deadline_ms is not None and (
                not isinstance(deadline_ms, int) or isinstance(deadline_ms, bool) or deadline_ms <= 0
            ):
                raise ValueError("deadline_ms must be a positive integer or None")
            ordered_actions = tuple(dict.fromkeys(actions))
            adefs = self._actor_action_defs(slot)
            for act_name in ordered_actions:
                adef = adefs.get(act_name)
                if adef is None:
                    raise ValueError(f"Cannot expose unregistered action {act_name!r}")
                if adef.destructive and not allow_destructive:
                    raise ValueError(
                        f"Destructive action {act_name!r} cannot be exposed without allow_destructive=True"
                    )

            prev = slot.exposed
            new_exposed = ExposedState(name=name, actions=ordered_actions, deadline_ms=deadline_ms)
            # Spec 7.8 / 8.1: setting or resetting deadline_ms MUST always refresh deadline_at_ms and advance seq.
            # Pure reordering of identical action sets with no deadline change does NOT advance seq.
            if (
                name == prev.name
                and set(ordered_actions) == set(prev.actions)
                and deadline_ms is None
                and prev.deadline_ms is None
            ):
                return slot.current_seq

            removed = set(prev.actions) - set(ordered_actions)
            slot.exposed = new_exposed
            slot.deadline_at_ms = (self._clock_ms() + deadline_ms) if deadline_ms is not None else None
            slot.current_seq += 1

            # Zero any removed state signals immediately (suppress release edge) and notify local backend
            for act_name in removed:
                adef = adefs.get(act_name)
                if adef is not None and adef.kind == "signal" and adef.mode == "state":
                    self._zero_signal(slot, act_name, suppress_release_edge=True)

            return slot.current_seq

    def update_actor_actions(
        self,
        actor: str,
        *,
        upsert: dict[str, dict[str, Any]] | None = None,
        remove: Sequence[str] | None = None,
        replace: bool = False,
        allow_destructive: bool = False,
    ) -> int:
        """Dynamically update an actor's action definitions (`dynamic_actions` extension).

        - Validates `upsert` definitions with the same strict schema checks as `register_actions`.
        - Strips deleted or newly-destructive actions (unless `allow_destructive=True`) from `exposed.actions`
          and zeroes affected `state` signals immediately with release-edge suppression.
        - Emits `actions_updated` (with `current_seq`) as an OutPipeline ordering barrier and advances `current_seq`.
        """
        if not self._allow_dynamic_actions:
            raise RuntimeError("dynamic_actions extension is disabled on this host")
        if replace and remove:
            raise ValueError("replace=True and remove are mutually exclusive")
        if not replace and not upsert and not remove:
            raise ValueError("update_actor_actions requires upsert, remove, or replace=True")

        with self._lock:
            slot = self._require_slot(actor)
            parsed_upserts: dict[str, ActionDef] = {}
            if upsert:
                for name, raw in upsert.items():
                    parsed_upserts[name] = _parse_action_def(name, raw)

            unique_removes = list(dict.fromkeys(remove or ()))
            for name in unique_removes:
                if not isinstance(name, str) or not name:
                    raise ValueError("remove entries must be non-empty strings")

            prev_defs = self._actor_action_defs(slot)
            if replace:
                new_defs: dict[str, ActionDef] = dict(parsed_upserts)
                removed_names = set(prev_defs.keys()) - set(new_defs.keys())
            else:
                new_defs = dict(prev_defs)
                for name in unique_removes:
                    new_defs.pop(name, None)
                new_defs.update(parsed_upserts)
                removed_names = set(unique_removes) - set(parsed_upserts.keys())

            # Avoid emitting a no-op actions_updated or advancing seq when effective defs did not change
            if not replace and new_defs == prev_defs:
                return slot.current_seq

            # Strip any action whose kind/mode/value_type changed incompatibly (including replace=True)
            redefined_incompatible = {
                name
                for name, new_def in parsed_upserts.items()
                if name in prev_defs
                and (
                    new_def.kind != prev_defs[name].kind
                    or (
                        prev_defs[name].kind == "signal"
                        and (
                            new_def.mode != prev_defs[name].mode
                            or new_def.value_type != prev_defs[name].value_type
                        )
                    )
                )
            }
            # Enforce destructive gate on upserted actions currently in exposed.actions (K2)
            demoted_destructive = (
                set()
                if allow_destructive
                else {
                    name
                    for name, new_def in parsed_upserts.items()
                    if new_def.destructive and name in slot.exposed.actions
                }
            )

            slot.action_defs_override = new_defs

            for act_name in removed_names | redefined_incompatible | demoted_destructive:
                old_def = prev_defs.get(act_name)
                if old_def is not None and old_def.kind == "signal" and old_def.mode == "state":
                    self._zero_signal(slot, act_name, suppress_release_edge=True)
                if act_name in removed_names | redefined_incompatible:
                    slot.prev_bool_signals.pop(act_name, None)
                    slot.cur_bool_signals.pop(act_name, None)

            for name, adef in parsed_upserts.items():
                if adef.kind == "signal" and adef.mode == "state" and adef.value_type == "bool":
                    slot.prev_bool_signals.setdefault(name, False)
                    slot.cur_bool_signals.setdefault(name, False)

            strip_from_exposed = removed_names | redefined_incompatible | demoted_destructive
            if strip_from_exposed:
                filtered = tuple(a for a in slot.exposed.actions if a not in strip_from_exposed)
                if filtered != slot.exposed.actions:
                    slot.exposed = ExposedState(
                        name=slot.exposed.name,
                        actions=filtered,
                        deadline_ms=slot.exposed.deadline_ms,
                    )

            slot.current_seq += 1

            wire_msg: dict[str, Any] = {
                "type": "actions_updated",
                "actor": actor,
                "current_seq": slot.current_seq,
            }
            if parsed_upserts:
                wire_msg["upsert"] = {name: adef.to_wire() for name, adef in parsed_upserts.items()}
            if unique_removes:
                wire_msg["remove"] = unique_removes
            if replace:
                wire_msg["replace"] = True
            self._out.enqueue_barrier_event(slot.network_conn_id, wire_msg, actor=actor)
            return slot.current_seq

    def advance_seq(self, actor: str) -> int:
        """Explicitly advance an actor's `current_seq` on decision-state change (Spec 7.8)."""
        with self._lock:
            slot = self._require_slot(actor)
            slot.current_seq += 1
            return slot.current_seq

    # ── Backend API: Connection / Local Device Lifecycle ──────────────────

    def attach_connection(
        self,
        conn_id: str,
        actors: Sequence[str],
        *,
        reconnected: bool = False,
    ) -> None:
        """Bind a network Agent Backend connection to one or more declared actors."""
        with self._lock:
            for actor in actors:
                slot = self._require_slot(actor)
                if slot.retired:
                    raise ValueError(f"Actor {actor!r} was retired and cannot be reused in this session")
                if slot.spec.allowed_backends == "local":
                    raise ValueError(f"Actor {actor!r} only allows local backends")
            self._inbox.append(("attach_conn", (conn_id, tuple(actors), reconnected)))

    def detach_connection(self, conn_id: str, reason: str = "disconnected") -> None:
        """Enqueue network disconnect; zeros all state signals for bound actors."""
        with self._lock:
            self._inbox.append(("detach_conn", (conn_id, reason)))

    def detach_actor(self, conn_id: str, actor: str, reason: str = "disconnected") -> None:
        """Enqueue network disconnect for a single actor bound to `conn_id`."""
        with self._lock:
            self._inbox.append(("detach_actor", (conn_id, actor, reason)))

    def leave_actor(self, conn_id: str, actor: str) -> None:
        """Enqueue voluntary leave for an actor; retires slot and zeros signals."""
        with self._lock:
            self._inbox.append(("leave_actor", (conn_id, actor)))

    def kick_actor(self, actor: str, reason: str = "kicked") -> None:
        """Game-side kick for a disconnected actor; retires slot, cancels goals, zeros signals."""
        with self._lock:
            slot = self._require_slot(actor)
            if slot.network_conn_id is not None:
                raise ValueError(f"Cannot kick connected actor {actor!r}; only disconnected actors may be kicked")
            self._inbox.append(("kick_actor", (actor, reason)))

    def bind_local_device(self, actor: str, backend: LocalBackendCallback | None = None) -> None:
        """Bind a local physical device backend to an actor slot."""
        with self._lock:
            slot = self._require_slot(actor)
            if slot.retired:
                raise ValueError(f"Actor {actor!r} was retired")
            if slot.spec.allowed_backends == "agent":
                raise ValueError(f"Actor {actor!r} only allows agent backends")
            self._inbox.append(("bind_local", (actor, backend)))

    def unbind_local_device(self, actor: str, reason: str = "disconnected") -> None:
        """Unbind local physical device; zeros all state signals immediately."""
        with self._lock:
            self._inbox.append(("unbind_local", (actor, reason)))

    # ── Backend API: Input Submission (Unified FIFO) ──────────────────────

    def submit_network_message(self, conn_id: str, msg: dict[str, Any]) -> bool:
        """Enqueue a raw network input message from Agent Backend (bounded by `max_inbox_size`).

        Returns `True` if accepted or `False` if dropped due to backpressure.
        `goal.cancel` and `sync` receive 256 reserved headroom slots above `max_inbox_size`.
        """
        with self._lock:
            mtype = msg.get("type") if isinstance(msg, dict) else None
            limit = self._max_inbox_size + 256 if mtype in ("goal.cancel", "sync") else self._max_inbox_size
            if len(self._inbox) >= limit:
                return False
            self._inbox.append(("net_msg", (conn_id, copy.deepcopy(msg))))
            return True

    def submit_local_act(
        self,
        actor: str,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Enqueue a local physical device act (same gate & params check, no ack/token)."""
        with self._lock:
            self._inbox.append(("local_act", (actor, action, copy.deepcopy(params or {}))))

    def submit_local_signal(self, actor: str, action: str, value: Any) -> None:
        """Enqueue a local physical device signal (no ttl_ms lease, same gate & validation)."""
        with self._lock:
            self._inbox.append(("local_signal", (actor, action, copy.deepcopy(value))))

    # ── GJ API: Tick & Consumption ────────────────────────────────────────

    def tick(self, dt_ms: int = 16) -> None:
        """Drain unified FIFO inbox, expire leases, and update bool edge states."""
        _ = dt_ms
        with self._lock:
            now = self._clock_ms()

            # Clear per-tick transient buffers and snapshot previous bool states
            for slot in self._slots.values():
                slot.pending_acts.clear()
                slot.pending_goal_starts.clear()
                slot.pending_goal_cancels.clear()
                slot.deltas.clear()
                for name, cur_val in slot.cur_bool_signals.items():
                    slot.prev_bool_signals[name] = cur_val

            # Drain FIFO strictly in arrival order
            while self._inbox:
                kind, payload = self._inbox.popleft()
                if kind == "attach_conn":
                    self._apply_attach_conn(*payload)
                elif kind == "detach_conn":
                    self._apply_detach_conn(*payload)
                elif kind == "detach_actor":
                    self._apply_detach_actor(*payload)
                elif kind == "leave_actor":
                    self._apply_leave_actor(*payload)
                elif kind == "kick_actor":
                    self._apply_kick_actor(*payload)
                elif kind == "bind_local":
                    self._apply_bind_local(*payload)
                elif kind == "unbind_local":
                    self._apply_unbind_local(*payload)
                elif kind == "net_msg":
                    self._handle_net_msg(payload[0], payload[1], now)
                elif kind == "local_act":
                    self._handle_local_act(*payload)
                elif kind == "local_signal":
                    self._handle_local_signal(*payload)

            # Expire network signal leases & evict stale dedup/finished_goals
            for slot in self._slots.values():
                expired_actions = [
                    act_name
                    for act_name, sig in slot.signals.items()
                    if sig.expires_at_ms is not None and now >= sig.expires_at_ms
                ]
                for act_name in expired_actions:
                    self._zero_signal(slot, act_name, suppress_release_edge=True)

                self._evict_dedup(slot, now)
                self._evict_finished_goals(slot, now)

                # Update current bool signal edge snapshot
                for name, adef in self._actor_action_defs(slot).items():
                    if adef.kind == "signal" and adef.mode == "state" and adef.value_type == "bool":
                        slot.cur_bool_signals[name] = bool(self.get_signal_state(slot.spec.actor, name))

            # Release matured delayed omniscient spectator frames & thought_events
            self._flush_omniscient_delay_queue(now)

    def poll_actor_events(self) -> list[ActorEvent]:
        with self._lock:
            out = list(self._actor_events)
            self._actor_events.clear()
            return out

    def poll_thoughts(self) -> list[ThoughtMessage]:
        """Return actor upstream thoughts received via the `thought` extension."""
        with self._lock:
            out = list(self._thoughts)
            self._thoughts.clear()
            return out

    def poll_acts(self, actor: str) -> list[ActCommand]:
        with self._lock:
            slot = self._require_slot(actor)
            out = list(slot.pending_acts)
            slot.pending_acts.clear()
            return out

    def poll_goal_starts(self, actor: str) -> list[GoalStartCommand]:
        with self._lock:
            slot = self._require_slot(actor)
            out = list(slot.pending_goal_starts)
            slot.pending_goal_starts.clear()
            return out

    def poll_goal_cancels(self, actor: str) -> list[GoalCancelCommand]:
        with self._lock:
            slot = self._require_slot(actor)
            out = list(slot.pending_goal_cancels)
            slot.pending_goal_cancels.clear()
            return out

    def get_signal_state(self, actor: str, action: str) -> Any:
        with self._lock:
            slot = self._require_slot(actor)
            adef = self._actor_action_defs(slot).get(action)
            if adef is None or adef.kind != "signal" or adef.mode != "state":
                raise KeyError(f"{action!r} is not a registered state signal")
            sig = slot.signals.get(action)
            if sig is None:
                return adef.resolved_default()
            return copy.deepcopy(sig.value)

    def is_just_pressed(self, actor: str, action: str) -> bool:
        with self._lock:
            slot = self._require_slot(actor)
            return (not slot.prev_bool_signals.get(action, False)) and slot.cur_bool_signals.get(action, False)

    def is_just_released(self, actor: str, action: str) -> bool:
        with self._lock:
            slot = self._require_slot(actor)
            return slot.prev_bool_signals.get(action, False) and (not slot.cur_bool_signals.get(action, False))

    def consume_deltas(self, actor: str, action: str) -> list[Any]:
        with self._lock:
            slot = self._require_slot(actor)
            out = list(slot.deltas.get(action, ()))
            slot.deltas.pop(action, None)
            return out

    def reset_signal(self, actor: str, action: str) -> None:
        """Force-zero a state signal from game rules and clear local Toggle state."""
        with self._lock:
            slot = self._require_slot(actor)
            adef = self._actor_action_defs(slot).get(action)
            if adef is None or adef.kind != "signal" or adef.mode != "state":
                raise KeyError(f"{action!r} is not a registered state signal")
            self._zero_signal(slot, action, suppress_release_edge=True)

    # ── GJ API: Minimal Out hooks (ack / goal completion / frame) ─────────

    def emit_ack(
        self,
        actor: str,
        req_id: str | None,
        ok: bool,
        code: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Record game execution outcome into dedup cache and emit wire `ack`."""
        if req_id is None:
            return  # Local physical device act has no wire ack

        with self._lock:
            slot = self._require_slot(actor)
            inflight = slot.in_flight.get(req_id)

            # Pre-validate K4 wire schema invariants BEFORE mutating goal/in_flight state
            if payload is not None and not isinstance(payload, dict):
                raise ValueError("ack payload must be a dict or None")
            if inflight is None and req_id in slot.dedup:
                raise ValueError(f"Duplicate emit_ack for already-completed req_id {req_id!r}")
            effective_code = (code or "action_failed") if not ok else code
            merged_payload = payload or {}
            if (not ok or effective_code == "noop") and "goal_status" in merged_payload:
                raise ValueError("ack.goal_status MUST NOT be present when ok=False or code='noop' (Spec 8.2)")
            if "goal_status" in merged_payload:
                raise ValueError("ack.goal_status is managed by host goal state")
            if (inflight is None or inflight.kind not in ("goal.start", "goal.cancel")) and (
                "goal_status" in merged_payload or "goal_id" in merged_payload
            ):
                raise ValueError("payload must not inject goal_status/goal_id on non-goal ack")
            if (
                inflight is not None
                and inflight.kind == "goal.cancel"
                and ok
                and effective_code == "noop"
                and inflight.goal_id is not None
                and (inflight.goal_id in slot.active_goals or inflight.goal_id in slot.pending_goals)
            ):
                raise ValueError("Cannot emit code='noop' for an existing pending or active goal")
            if effective_code == "seq_stale":
                cseq = merged_payload.get("current_seq")
                if not isinstance(cseq, int) or isinstance(cseq, bool) or cseq < 0 or cseq > 10**18:
                    raise ValueError("ack with code='seq_stale' requires integer 'current_seq' in [0, 10**18]")
            elif effective_code == "not_controllable":
                if (
                    not isinstance(merged_payload.get("exposed_name"), str)
                    or not merged_payload["exposed_name"]
                    or not isinstance(merged_payload.get("actions"), list)
                ):
                    raise ValueError("ack with code='not_controllable' requires 'exposed_name' and 'actions'")
            elif effective_code == "invalid_params":
                pp = merged_payload.get("param_path")
                if not isinstance(pp, str) or not pp:
                    raise ValueError("ack with code='invalid_params' requires non-empty string 'param_path'")

            inflight = slot.in_flight.pop(req_id, None)
            # Route ack to active connection if actor reconnected before emit_ack
            conn_id = (
                slot.network_conn_id
                if slot.network_conn_id is not None
                else (inflight.conn_id if inflight is not None else None)
            )

            ack: dict[str, Any] = {
                "type": "ack",
                "actor": actor,
                "id": req_id,
                "ok": bool(ok),
            }
            if not ok:
                ack["code"] = effective_code
            elif effective_code is not None:
                ack["code"] = effective_code

            if inflight is not None and inflight.kind == "goal.start":
                if ok and inflight.goal_id is not None:
                    pending = slot.pending_goals.pop(inflight.goal_id, None)
                    if pending is not None:
                        pending.status = "running"
                        slot.active_goals[pending.goal_id] = pending
                        goal: GoalInstance | None = pending
                    else:
                        goal = slot.active_goals.get(inflight.goal_id) or slot.finished_goals.get(inflight.goal_id)
                    if goal is not None:
                        ack["goal_id"] = goal.goal_id
                        ack["goal_status"] = goal.status
                        if goal.status != "running" and goal.reason is not None:
                            ack["reason"] = goal.reason
                elif not ok and inflight.goal_id is not None:
                    # Rejected goal.start must NOT carry goal_status and never enters active_goals/finished_goals
                    slot.pending_goals.pop(inflight.goal_id, None)
                    slot.active_goals.pop(inflight.goal_id, None)
            elif inflight is not None and inflight.kind == "goal.cancel":
                if ok and effective_code != "noop" and inflight.goal_id is not None:
                    goal = slot.active_goals.get(inflight.goal_id) or slot.finished_goals.get(inflight.goal_id)
                    if goal is None:
                        pending_goal = slot.pending_goals.pop(inflight.goal_id, None)
                        if pending_goal is not None:
                            now_cancel = self._clock_ms()
                            cancel_reason = (
                                merged_payload.get("reason")
                                if isinstance(merged_payload.get("reason"), str) and merged_payload["reason"]
                                else None
                            )
                            pending_goal.status = "cancelled"
                            pending_goal.reason = cancel_reason
                            pending_goal.finished_at_ms = now_cancel
                            slot.finished_goals[pending_goal.goal_id] = pending_goal
                            slot.finished_goals.move_to_end(pending_goal.goal_id)
                            self._evict_finished_goals(slot, now_cancel)
                            cancel_ev: dict[str, Any] = {
                                "type": "goal_event",
                                "actor": actor,
                                "goal_id": pending_goal.goal_id,
                                "status": "cancelled",
                            }
                            if cancel_reason is not None:
                                cancel_ev["reason"] = cancel_reason
                            self._emit(conn_id, cancel_ev)
                            goal = pending_goal
                    if goal is not None:
                        ack["goal_id"] = goal.goal_id
                        ack["goal_status"] = goal.status
                        if goal.reason is not None:
                            ack["reason"] = goal.reason

            if merged_payload:
                for k, v in merged_payload.items():
                    if k not in ack:
                        ack[k] = v

            # Spec 7.5 & 7.7: executed requests (including business failures) are cached in dedup,
            # except `noop` which MUST NOT be cached.
            if not (ok and ack.get("code") == "noop"):
                now = self._clock_ms()
                slot.dedup[req_id] = (now, copy.deepcopy(ack))
                slot.dedup.move_to_end(req_id)
                self._evict_dedup(slot, now)
            self._emit(conn_id, ack)

    def complete_goal(
        self,
        actor: str,
        goal_id: str,
        status: str,
        reason: str | None = None,
    ) -> None:
        """Transition an active goal to a terminal status and emit `goal_event`."""
        if status not in TERMINAL_GOAL_STATUSES:
            raise ValueError(f"Terminal goal status must be one of {sorted(TERMINAL_GOAL_STATUSES)}")
        with self._lock:
            slot = self._require_slot(actor)
            goal = slot.active_goals.pop(goal_id, None) or slot.pending_goals.pop(goal_id, None)
            if goal is None:
                return
            now = self._clock_ms()
            goal.status = status  # type: ignore[assignment]
            goal.reason = reason
            goal.finished_at_ms = now
            slot.finished_goals[goal_id] = goal
            slot.finished_goals.move_to_end(goal_id)
            self._evict_finished_goals(slot, now)

            ev: dict[str, Any] = {
                "type": "goal_event",
                "actor": actor,
                "goal_id": goal_id,
                "status": status,
            }
            if reason is not None:
                ev["reason"] = reason
            self._emit(slot.network_conn_id, ev)

    def emit_goal_progress(self, actor: str, goal_id: str, progress: float) -> None:
        """Emit a `running` progress `goal_event` for an active goal (Spec 8.3)."""
        if not _is_finite_number(progress) or not (0.0 <= float(progress) <= 1.0):
            raise ValueError("progress must be a finite number between 0.0 and 1.0")
        with self._lock:
            slot = self._require_slot(actor)
            goal = slot.active_goals.get(goal_id)
            if goal is None:
                return
            p = float(progress)
            goal.progress = p
            self._emit(
                slot.network_conn_id,
                {
                    "type": "goal_event",
                    "actor": actor,
                    "goal_id": goal_id,
                    "status": "running",
                    "progress": p,
                },
            )

    def emit_frame(
        self,
        actor: str,
        state: dict[str, Any],
        goals: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        """Emit a semantic `frame` for `actor` with current_seq and exposed gate."""
        with self._lock:
            slot = self._require_slot(actor)
            frame: dict[str, Any] = {
                "type": "frame",
                "actor": actor,
                "seq": slot.current_seq,
                "exposed": self._exposed_wire(slot),
                "state": copy.deepcopy(state),
            }
            if goals is not None:
                frame["goals"] = list(goals)
            elif slot.active_goals:
                frame["goals"] = [g.to_wire() for g in slot.active_goals.values()]
            self._emit(slot.network_conn_id, frame)

    # ── Spectator extension (read-only, seat-free public frames) ──────────

    def attach_spectator(self, conn_id: str) -> dict[str, Any]:
        """Register a read-only spectator connection and return the latest cached frame."""
        with self._lock:
            self._spectator_conns.add(conn_id)
            if self._last_spectator_frame is not None:
                return copy.deepcopy(self._last_spectator_frame)
            return {
                "type": "frame",
                "actor": "spectator",
                "seq": self._spectator_seq,
                "exposed": {"name": "waiting", "actions": []},
                "state": {},
            }

    def detach_spectator(self, conn_id: str) -> None:
        """Unregister a read-only spectator connection without touching any actor slot."""
        with self._lock:
            self._spectator_conns.discard(conn_id)

    def get_spectator_frame(self) -> dict[str, Any]:
        """Return the latest spectator frame without advancing `_spectator_seq`."""
        with self._lock:
            if self._last_spectator_frame is not None:
                return copy.deepcopy(self._last_spectator_frame)
            return {
                "type": "frame",
                "actor": "spectator",
                "seq": self._spectator_seq,
                "exposed": {"name": "waiting", "actions": []},
                "state": {},
            }

    def emit_spectator_frame(
        self,
        state: dict[str, Any],
        *,
        exposed_name: str = "spectating",
        seq: int | None = None,
    ) -> None:
        """Broadcast a read-only public frame to all attached spectators."""
        with self._lock:
            validate_exposed_name(exposed_name)
            # Validate BEFORE caching so forbidden keys can never poison _last_spectator_frame (B3)
            validate_player_state(state)
            if seq is not None:
                if not isinstance(seq, int) or isinstance(seq, bool) or seq < self._spectator_seq:
                    raise ValueError(
                        f"spectator frame seq must be an integer >= {self._spectator_seq}, got {seq!r}"
                    )
                self._spectator_seq = seq
            else:
                self._spectator_seq += 1
            frame: dict[str, Any] = {
                "type": "frame",
                "actor": "spectator",
                "seq": self._spectator_seq,
                "exposed": {"name": exposed_name, "actions": []},
                "state": copy.deepcopy(state),
            }
            self._last_spectator_frame = frame
            for cid in list(self._spectator_conns):
                self._out.enqueue_spectator_frame(cid, copy.deepcopy(frame))
            # While post_match is locked OR delayed has not yet released any omniscient frame,
            # forward public frames to omniscient spectators so they never sit on a blank view (Q4).
            if (self._omniscient_release_policy == "post_match" and not self._omniscient_unlocked) or (
                self._omniscient_release_policy == "delayed" and self._last_released_omniscient_frame is None
            ):
                for cid in list(self._omniscient_conns):
                    self._out.enqueue_spectator_frame(cid, copy.deepcopy(frame))

    # ── Omniscient Spectator extension (`spectator_omniscient`) ───────────

    def attach_omniscient_spectator(self, conn_id: str) -> dict[str, Any]:
        """Register an authorized omniscient spectator and return only the released-safe frame."""
        with self._lock:
            self._omniscient_conns.add(conn_id)
            return self.get_omniscient_frame()

    def detach_omniscient_spectator(self, conn_id: str) -> None:
        with self._lock:
            self._omniscient_conns.discard(conn_id)

    def get_omniscient_frame(self) -> dict[str, Any]:
        """Return latest RELEASED omniscient frame without advancing seq (never leaks delayed/locked state)."""
        with self._lock:
            if self._omniscient_unlocked and self._last_released_omniscient_frame is not None:
                return copy.deepcopy(self._last_released_omniscient_frame)
            return self.get_spectator_frame()

    def emit_omniscient_frame(
        self,
        state: dict[str, Any],
        *,
        exposed_name: str = "spectating",
        seq: int | None = None,
    ) -> None:
        """Emit an omniscient spectator frame subject to server-enforced release policy & delay."""
        with self._lock:
            validate_exposed_name(exposed_name)
            validate_omniscient_state(state)
            if seq is not None:
                if not isinstance(seq, int) or isinstance(seq, bool) or seq < self._omniscient_seq:
                    raise ValueError(
                        f"omniscient frame seq must be an integer >= {self._omniscient_seq}, got {seq!r}"
                    )
                self._omniscient_seq = seq
            else:
                self._omniscient_seq += 1
            frame: dict[str, Any] = {
                "type": "frame",
                "actor": "spectator_omniscient",
                "seq": self._omniscient_seq,
                "exposed": {"name": exposed_name, "actions": []},
                "state": copy.deepcopy(state),
            }
            if self._omniscient_release_policy == "live":
                self._last_released_omniscient_frame = frame
                for cid in list(self._omniscient_conns):
                    self._out.enqueue_omniscient_frame(cid, copy.deepcopy(frame))
            elif self._omniscient_release_policy == "delayed":
                release_at = self._clock_ms() + self._omniscient_delay_ms
                fq = self._omniscient_frame_queue
                if fq.maxlen is not None and len(fq) >= fq.maxlen:
                    self._dropped_omniscient_frames += 1
                fq.append((release_at, frame))
            else:  # post_match
                if self._omniscient_unlocked:
                    self._last_released_omniscient_frame = frame
                    for cid in list(self._omniscient_conns):
                        self._out.enqueue_omniscient_frame(cid, copy.deepcopy(frame))
                else:
                    self._post_match_omniscient_frame = frame

    def unlock_omniscient(self) -> None:
        """Unlock `post_match` omniscient view, emitting final omniscient frame & buffered thoughts."""
        with self._lock:
            self._omniscient_unlocked = True
            if self._post_match_omniscient_frame is not None:
                frame = self._post_match_omniscient_frame
                self._post_match_omniscient_frame = None
                self._last_released_omniscient_frame = frame
                for cid in list(self._omniscient_conns):
                    self._out.enqueue_omniscient_frame(cid, copy.deepcopy(frame))
            if self._post_match_thoughts:
                buffered = list(self._post_match_thoughts)
                self._post_match_thoughts.clear()
                if self._dropped_post_match_thoughts > 0:
                    dropped = self._dropped_post_match_thoughts
                    self._dropped_post_match_thoughts = 0
                    for cid in list(self._omniscient_conns):
                        self._out.enqueue_thought_event(
                            cid,
                            {
                                "type": "thought_event",
                                "actor": "$system",
                                "text": f"[buffer_overflow] {dropped} buffered thought_event(s) dropped before unlock",
                                "emitted_ms": self._clock_ms(),
                            },
                        )
                for ev in buffered:
                    for cid in list(self._omniscient_conns):
                        self._out.enqueue_thought_event(cid, copy.deepcopy(ev))

    def relock_omniscient(self) -> None:
        """Re-arm `post_match` lock between matches and purge cached/queued omniscient state.

        This is a no-op when `omniscient_release_policy` is `"live"` or `"delayed"`.
        """
        with self._lock:
            if self._omniscient_release_policy == "post_match":
                self._omniscient_unlocked = False
                self._last_released_omniscient_frame = None
                self._post_match_omniscient_frame = None
                self._post_match_thoughts.clear()
                self._dropped_omniscient_frames = 0
                self._dropped_post_match_thoughts = 0
                self._out.clear_omniscient_pending()

    def _enqueue_omniscient_thought(self, thought: ThoughtMessage, now: int) -> None:
        ev = thought.to_wire()
        if self._omniscient_release_policy == "live":
            for cid in list(self._omniscient_conns):
                self._out.enqueue_thought_event(cid, copy.deepcopy(ev))
        elif self._omniscient_release_policy == "delayed":
            q = self._omniscient_thought_queue
            if q.maxlen is not None and len(q) >= q.maxlen:
                self._dropped_omniscient_thoughts += 1
            q.append((now + self._omniscient_delay_ms, ev))
        else:  # post_match
            if self._omniscient_unlocked:
                for cid in list(self._omniscient_conns):
                    self._out.enqueue_thought_event(cid, copy.deepcopy(ev))
            else:
                q = self._post_match_thoughts
                if q.maxlen is not None and len(q) >= q.maxlen:
                    self._dropped_post_match_thoughts += 1
                q.append(ev)

    def _flush_omniscient_delay_queue(self, now: int) -> None:
        # Flush matured frames before thoughts so thoughts cannot evict or overtake frames.
        if self._omniscient_frame_queue and self._omniscient_frame_queue[0][0] <= now and self._dropped_omniscient_frames > 0:
            dropped_frames = self._dropped_omniscient_frames
            self._dropped_omniscient_frames = 0
            for cid in list(self._omniscient_conns):
                self._out.enqueue_thought_event(
                    cid,
                    {
                        "type": "thought_event",
                        "actor": "$system",
                        "text": f"[buffer_overflow] {dropped_frames} delayed omniscient frame(s) dropped before release",
                        "emitted_ms": now,
                    },
                )
        while self._omniscient_frame_queue and self._omniscient_frame_queue[0][0] <= now:
            _, msg = self._omniscient_frame_queue.popleft()
            self._last_released_omniscient_frame = msg
            for cid in list(self._omniscient_conns):
                self._out.enqueue_omniscient_frame(cid, copy.deepcopy(msg))
        if self._omniscient_thought_queue and self._omniscient_thought_queue[0][0] <= now and self._dropped_omniscient_thoughts > 0:
            dropped = self._dropped_omniscient_thoughts
            self._dropped_omniscient_thoughts = 0
            for cid in list(self._omniscient_conns):
                self._out.enqueue_thought_event(
                    cid,
                    {
                        "type": "thought_event",
                        "actor": "$system",
                        "text": f"[buffer_overflow] {dropped} buffered thought_event(s) dropped before release",
                        "emitted_ms": now,
                    },
                )
        while self._omniscient_thought_queue and self._omniscient_thought_queue[0][0] <= now:
            _, msg = self._omniscient_thought_queue.popleft()
            for cid in list(self._omniscient_conns):
                self._out.enqueue_thought_event(cid, copy.deepcopy(msg))

    # ── Handoff extension (`handoff`, Make-Before-Break) ──────────────────

    def emit_handoff(
        self,
        actor: str,
        target_uri: str,
        *,
        auth: dict[str, Any] | None = None,
        expires_ms: int | None = None,
        reason: str | None = None,
    ) -> None:
        """Send a Make-Before-Break `handoff` directive without retiring the actor slot.

        `host.tick()` must drain `attach_connection()` before calling `emit_handoff()`.
        """
        if not self._allow_handoff:
            raise RuntimeError("handoff extension is disabled on this host")
        if not isinstance(target_uri, str) or not (
            target_uri.startswith("ws://") or target_uri.startswith("wss://")
        ):
            raise ValueError("handoff.target_uri must be a ws:// or wss:// URI")
        if auth is not None:
            if (
                not isinstance(auth, dict)
                or not isinstance(auth.get("scheme"), str)
                or not auth["scheme"]
                or not isinstance(auth.get("credential"), str)
                or not auth["credential"]
            ):
                raise ValueError("handoff.auth must contain non-empty string 'scheme' and 'credential'")
        if expires_ms is not None and (
            not isinstance(expires_ms, int) or isinstance(expires_ms, bool) or expires_ms <= 0 or expires_ms > 86_400_000
        ):
            raise ValueError("handoff.expires_ms must be a positive integer <= 86400000")
        if reason is not None:
            validate_exposed_name(reason)

        with self._lock:
            slot = self._require_slot(actor)
            if slot.retired or slot.network_conn_id is None:
                raise RuntimeError(f"Cannot emit handoff for disconnected or retired actor {actor!r}")
            msg: dict[str, Any] = {
                "type": "handoff",
                "actor": actor,
                "target_uri": target_uri,
            }
            if auth is not None:
                msg["auth"] = copy.deepcopy(auth)
            if expires_ms is not None:
                msg["expires_ms"] = expires_ms
            if reason is not None:
                msg["reason"] = reason
            expires_at_ms = (self._clock_ms() + expires_ms) if expires_ms is not None else None
            self._out.enqueue_non_frame(slot.network_conn_id, msg, actor=actor, expires_at_ms=expires_at_ms)

    # ── GJ API: Haptic bypass (UX only; silently ignored for AX) ──────────

    def trigger_haptic_pulse(
        self,
        actor: str,
        low_freq: float,
        high_freq: float,
        duration_ms: int,
    ) -> None:
        """Route a dual-motor haptic pulse to local UX backend (ignored for AX)."""
        if not _is_finite_number(low_freq) or not (0.0 <= float(low_freq) <= 1.0):
            raise ValueError("low_freq must be a finite number between 0.0 and 1.0")
        if not _is_finite_number(high_freq) or not (0.0 <= float(high_freq) <= 1.0):
            raise ValueError("high_freq must be a finite number between 0.0 and 1.0")
        if not isinstance(duration_ms, int) or isinstance(duration_ms, bool) or duration_ms <= 0:
            raise ValueError("duration_ms must be a positive integer")
        with self._lock:
            slot = self._require_slot(actor)
            cb = getattr(slot.local_backend, "on_haptic_pulse", None) if slot.local_backend is not None else None
        if callable(cb):
            cb(actor, float(low_freq), float(high_freq), duration_ms)

    def clear_haptics(self, actor: str) -> None:
        """Clear active haptics on local UX backend (ignored for AX)."""
        with self._lock:
            slot = self._require_slot(actor)
            cb = getattr(slot.local_backend, "on_clear_haptics", None) if slot.local_backend is not None else None
        if callable(cb):
            cb(actor)

    # ── Internal FIFO handlers ────────────────────────────────────────────

    def _require_slot(self, actor: str) -> _ActorSlot:
        slot = self._slots.get(actor)
        if slot is None:
            raise KeyError(f"Undeclared actor {actor!r}")
        return slot

    def _emit(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "ack":
            self._out.enqueue_ack(conn_id, msg)
        elif mtype == "goal_event":
            self._out.enqueue_goal_event(conn_id, msg)
        elif mtype == "error":
            self._out.enqueue_error(conn_id, msg, actor=msg.get("actor"))
        elif mtype == "frame":
            self._out.enqueue_frame(conn_id, msg)
        else:
            raise ValueError(f"Unsupported outbound message type: {mtype!r}")

    def _zero_signal(
        self,
        slot: _ActorSlot,
        action: str,
        *,
        suppress_release_edge: bool = False,
    ) -> None:
        slot.signals.pop(action, None)
        if suppress_release_edge and (
            action in slot.prev_bool_signals or action in slot.cur_bool_signals
        ):
            slot.prev_bool_signals[action] = False
            slot.cur_bool_signals[action] = False
        if slot.local_backend is not None:
            slot.local_backend.on_reset_signal(slot.spec.actor, action)

    def _zero_all_signals(self, slot: _ActorSlot) -> None:
        for act_name in list(slot.signals.keys()):
            self._zero_signal(slot, act_name, suppress_release_edge=True)

    def _apply_attach_conn(self, conn_id: str, actors: tuple[str, ...], reconnected: bool) -> None:
        self._conn_actors[conn_id] = list(actors)
        ev_type = "reconnected" if reconnected else "joined"
        for actor in actors:
            slot = self._slots[actor]
            old_conn = slot.network_conn_id
            if old_conn is not None and old_conn != conn_id:
                old_list = self._conn_actors.get(old_conn)
                if old_list and actor in old_list:
                    old_list.remove(actor)
            slot.network_conn_id = conn_id
            self._out.rebind_actor_conn(actor, conn_id)
            self._actor_events.append(ActorEvent(type=ev_type, actor=actor))

    def _apply_detach_conn(self, conn_id: str, reason: str) -> None:
        actors = self._conn_actors.pop(conn_id, [])
        for actor in actors:
            slot = self._slots.get(actor)
            if slot is not None and slot.network_conn_id == conn_id:
                slot.network_conn_id = None
                self._zero_all_signals(slot)
                self._out.drop_actor_handoffs(actor)
                self._actor_events.append(ActorEvent(type="disconnected", actor=actor, reason=reason))

    def _apply_detach_actor(self, conn_id: str, actor: str, reason: str) -> None:
        slot = self._slots.get(actor)
        if slot is not None and slot.network_conn_id == conn_id:
            slot.network_conn_id = None
            self._zero_all_signals(slot)
            self._out.drop_actor_handoffs(actor)
            self._actor_events.append(ActorEvent(type="disconnected", actor=actor, reason=reason))
        conn_list = self._conn_actors.get(conn_id)
        if conn_list and actor in conn_list:
            conn_list.remove(actor)

    def _apply_leave_actor(self, conn_id: str, actor: str) -> None:
        slot = self._slots.get(actor)
        if slot is None or slot.network_conn_id != conn_id:
            return
        slot.network_conn_id = None
        slot.retired = True
        self._zero_all_signals(slot)
        self._out.drop_actor_handoffs(actor)
        conn_list = self._conn_actors.get(conn_id)
        if conn_list and actor in conn_list:
            conn_list.remove(actor)
        self._actor_events.append(ActorEvent(type="left", actor=actor))

    def _apply_kick_actor(self, actor: str, reason: str) -> None:
        slot = self._slots.get(actor)
        if slot is None or slot.network_conn_id is not None:
            return
        conn_id = slot.network_conn_id
        slot.network_conn_id = None
        slot.retired = True
        self._zero_all_signals(slot)
        self._out.drop_actor_handoffs(actor)
        slot.pending_goals.clear()
        now = self._clock_ms()
        for gid in list(slot.active_goals.keys()):
            goal = slot.active_goals.pop(gid)
            goal.status = "cancelled"
            goal.reason = reason
            goal.finished_at_ms = now
            slot.finished_goals[gid] = goal
            slot.finished_goals.move_to_end(gid)
        self._evict_finished_goals(slot, now)
        if conn_id is not None:
            conn_list = self._conn_actors.get(conn_id)
            if conn_list and actor in conn_list:
                conn_list.remove(actor)
        self._actor_events.append(ActorEvent(type="left", actor=actor, reason=reason))

    def _apply_bind_local(self, actor: str, backend: LocalBackendCallback | None) -> None:
        slot = self._slots[actor]
        slot.local_backend = backend
        self._actor_events.append(ActorEvent(type="joined", actor=actor))

    def _apply_unbind_local(self, actor: str, reason: str) -> None:
        slot = self._slots.get(actor)
        if slot is None:
            return
        self._zero_all_signals(slot)
        slot.local_backend = None
        self._actor_events.append(ActorEvent(type="disconnected", actor=actor, reason=reason))

    # ── Network input message processing ──────────────────────────────────

    def _resolve_actor(self, conn_id: str, msg: dict[str, Any]) -> tuple[_ActorSlot | None, str | None, str | None]:
        """Returns (slot, actor_name, error_code)."""
        bound = self._conn_actors.get(conn_id, [])
        raw_actor = msg.get("actor")
        if raw_actor is not None:
            if not isinstance(raw_actor, str) or not raw_actor:
                return None, None, "malformed"
            if raw_actor not in bound:
                return None, raw_actor, "actor_unauthorized"
            slot = self._slots.get(raw_actor)
            if slot is None or slot.network_conn_id != conn_id or slot.retired:
                return None, raw_actor, "actor_unauthorized"
            return slot, raw_actor, None

        if len(bound) == 1:
            actor = bound[0]
            slot = self._slots.get(actor)
            if slot is None or slot.network_conn_id != conn_id or slot.retired:
                return None, actor, "actor_unauthorized"
            return slot, actor, None

        if len(bound) == 0:
            return None, None, "actor_unauthorized"
        return None, None, "malformed"  # Multi-actor connection must specify `actor`

    def record_external_warn(
        self,
        conn_id: str,
        actor: str,
        action: str,
        code: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Record an aggregated warn from an external backend layer (e.g., K5 auth rejection)."""
        with self._lock:
            self._out.record_warn(conn_id, actor, action, code, self._clock_ms(), extra)

    def _record_warn(
        self,
        conn_id: str,
        actor: str,
        action: str,
        code: str,
        now: int,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self._out.record_warn(conn_id, actor, action, code, now, extra)

    def _emit_error(self, conn_id: str, code: str, extra: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"type": "error", "code": code}
        if extra:
            msg.update(extra)
        self._emit(conn_id, msg)

    def _emit_reject_ack(
        self,
        conn_id: str,
        actor: str,
        req_id: str,
        code: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        msg: dict[str, Any] = {
            "type": "ack",
            "actor": actor,
            "id": req_id,
            "ok": False,
            "code": code,
        }
        if extra:
            msg.update(extra)
        self._emit(conn_id, msg)

    def _handle_net_msg(
        self,
        conn_id: str,
        msg: dict[str, Any],
        now: int,
    ) -> None:
        if not isinstance(msg, dict):
            self._emit_error(conn_id, "malformed")
            return
        mtype = msg.get("type")
        if mtype == "act":
            self._handle_net_act(conn_id, msg, now)
        elif mtype == "signal":
            self._handle_net_signal(conn_id, msg, now)
        elif mtype == "goal.start":
            self._handle_net_goal_start(conn_id, msg, now)
        elif mtype == "goal.cancel":
            self._handle_net_goal_cancel(conn_id, msg, now)
        elif mtype == "thought":
            self._handle_net_thought(conn_id, msg, now)
        elif mtype == "sync":
            raw_actor = msg.get("actor")
            if raw_actor is None:
                bound = list(self._conn_actors.get(conn_id, []))
                active_actors = [
                    a
                    for a in bound
                    if (s := self._slots.get(a)) is not None
                    and s.network_conn_id == conn_id
                    and not s.retired
                ]
                if not active_actors:
                    self._emit_error(conn_id, "actor_unauthorized")
                    return
                for a in active_actors:
                    self._actor_events.append(ActorEvent(type="sync_requested", actor=a))
                return
            slot, _actor, err = self._resolve_actor(conn_id, msg)
            if err is not None or slot is None:
                self._emit_error(conn_id, err or "malformed")
                return
            self._actor_events.append(ActorEvent(type="sync_requested", actor=slot.spec.actor))
        else:
            self._emit_error(conn_id, "malformed")

    def _handle_net_act(self, conn_id: str, msg: dict[str, Any], now: int) -> None:
        req_id = msg.get("id")
        slot, actor_name, actor_err = self._resolve_actor(conn_id, msg)
        if not isinstance(req_id, str) or not req_id or len(req_id) > self._max_id_length or actor_name is None:
            self._emit_error(conn_id, actor_err or "malformed")
            return
        if actor_err is not None or slot is None:
            # actor_unauthorized carries NO recovery fields (Spec 9.4)
            self._emit_reject_ack(conn_id, actor_name, req_id, actor_err or "actor_unauthorized")
            return

        # Dedup check (Spec 7.7)
        cached = self._dedup_lookup(slot, req_id, now)
        if cached is not None:
            self._emit(conn_id, copy.deepcopy(cached))
            return
        if req_id in slot.in_flight:
            return
        if len(slot.in_flight) >= self._max_in_flight_per_actor:
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "malformed",
                {"message": "too many in-flight requests"},
            )
            return

        action = msg.get("action")
        if not isinstance(action, str) or not action:
            self._emit_reject_ack(conn_id, actor_name, req_id, "malformed")
            return

        adef = self._actor_action_defs(slot).get(action)
        if adef is None or adef.kind != "act":
            self._emit_reject_ack(conn_id, actor_name, req_id, "unknown_action")
            return

        if action not in slot.exposed.actions:
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "not_controllable",
                {"exposed_name": slot.exposed.name, "actions": list(slot.exposed.actions)},
            )
            return

        if "params" not in msg or not isinstance(msg["params"], dict):
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "invalid_params",
                {"param_path": "params", "message": "params must be an object"},
            )
            return

        assert adef.params is not None
        ok, param_path, err_msg = validate_params_value(adef.params, msg["params"], path="params")
        if not ok:
            extra: dict[str, Any] = {"param_path": param_path or "params"}
            if err_msg:
                extra["message"] = err_msg
            self._emit_reject_ack(conn_id, actor_name, req_id, "invalid_params", extra)
            return

        if adef.strict_seq:
            state_seq = msg.get("state_seq")
            if (
                not isinstance(state_seq, int)
                or isinstance(state_seq, bool)
                or state_seq != slot.current_seq
            ):
                self._emit_reject_ack(
                    conn_id,
                    actor_name,
                    req_id,
                    "seq_stale",
                    {"current_seq": slot.current_seq},
                )
                return

        slot.in_flight[req_id] = _InFlightRequest(req_id=req_id, conn_id=conn_id, kind="act")
        slot.pending_acts.append(
            ActCommand(req_id=req_id, action=action, params=copy.deepcopy(msg["params"]), source="agent")
        )

    def _handle_net_signal(
        self,
        conn_id: str,
        msg: dict[str, Any],
        now: int,
    ) -> None:
        slot, actor_name, actor_err = self._resolve_actor(conn_id, msg)
        action = msg.get("action")
        if actor_name is None or not isinstance(action, str) or not action:
            self._emit_error(conn_id, actor_err or "malformed")
            return
        if actor_err is not None or slot is None:
            self._record_warn(conn_id, actor_name, action, actor_err or "actor_unauthorized", now)
            return

        if "params" in msg:
            self._record_warn(conn_id, actor_name, action, "malformed", now)
            return

        adef = self._actor_action_defs(slot).get(action)
        if adef is None or adef.kind != "signal":
            self._record_warn(conn_id, actor_name, action, "unknown_action", now)
            return

        if action not in slot.exposed.actions:
            self._record_warn(
                conn_id,
                actor_name,
                action,
                "not_controllable",
                now,
                {"exposed_name": slot.exposed.name, "actions": list(slot.exposed.actions)},
            )
            return

        if adef.mode == "delta":
            if "ttl_ms" in msg:
                self._record_warn(
                    conn_id,
                    actor_name,
                    action,
                    "invalid_params",
                    now,
                    {"param_path": "ttl_ms", "message": "delta signal must not include ttl_ms"},
                )
                return
            if "value" not in msg:
                self._record_warn(
                    conn_id,
                    actor_name,
                    action,
                    "invalid_params",
                    now,
                    {"param_path": "value", "message": "missing value"},
                )
                return
            val, err = _validate_signal_value(adef, msg["value"])
            if err is not None:
                self._record_warn(
                    conn_id,
                    actor_name,
                    action,
                    "invalid_params",
                    now,
                    {"param_path": "value", "message": err},
                )
                return
            slot.deltas.setdefault(action, []).append(val)
            return

        # state signal (Spec 7.3.1: ttl_ms must be an integer)
        ttl_ms = msg.get("ttl_ms")
        if not isinstance(ttl_ms, int) or isinstance(ttl_ms, bool):
            self._record_warn(
                conn_id,
                actor_name,
                action,
                "invalid_params",
                now,
                {"param_path": "ttl_ms", "message": "state signal requires integer ttl_ms"},
            )
            return

        if ttl_ms <= 0:
            # Explicit revoke: value may be omitted and is ignored if present
            self._zero_signal(slot, action)
            return

        if "value" not in msg:
            self._record_warn(
                conn_id,
                actor_name,
                action,
                "invalid_params",
                now,
                {"param_path": "value", "message": "missing value"},
            )
            return

        val, err = _validate_signal_value(adef, msg["value"])
        if err is not None:
            self._record_warn(
                conn_id,
                actor_name,
                action,
                "invalid_params",
                now,
                {"param_path": "value", "message": err},
            )
            return

        # Spec 7.3.1: silently truncate ttl_ms exceeding max_ttl_ms (no warn)
        effective_ttl = min(ttl_ms, adef.max_ttl_ms)
        slot.signals[action] = _SignalRuntime(value=val, expires_at_ms=now + effective_ttl)

    def _handle_net_goal_start(self, conn_id: str, msg: dict[str, Any], now: int) -> None:
        req_id = msg.get("id")
        slot, actor_name, actor_err = self._resolve_actor(conn_id, msg)
        if not isinstance(req_id, str) or not req_id or len(req_id) > self._max_id_length or actor_name is None:
            self._emit_error(conn_id, actor_err or "malformed")
            return
        if actor_err is not None or slot is None:
            self._emit_reject_ack(conn_id, actor_name, req_id, actor_err or "actor_unauthorized")
            return

        goal_id = msg.get("goal_id")
        if not isinstance(goal_id, str) or not goal_id or len(goal_id) > self._max_id_length:
            self._emit_reject_ack(conn_id, actor_name, req_id, "malformed")
            return

        # K3: unapproved in-flight goal.start waits for game emit_ack; NEVER fabricate ok=True running ack!
        existing_pending = slot.pending_goals.get(goal_id)
        if existing_pending is not None:
            if existing_pending.start_req_id == req_id:
                return
            self._emit_reject_ack(conn_id, actor_name, req_id, "id_conflict")
            return

        # Spec 7.7: resend of same (id, goal_id) returns latest goal status (even past dedup window while running)
        existing_active = slot.active_goals.get(goal_id)
        if existing_active is not None:
            if existing_active.start_req_id == req_id:
                self._emit(
                    conn_id,
                    {
                        "type": "ack",
                        "actor": actor_name,
                        "id": req_id,
                        "ok": True,
                        "goal_id": goal_id,
                        "goal_status": "running",
                    },
                )
                return
            self._emit_reject_ack(conn_id, actor_name, req_id, "id_conflict")
            return

        existing_finished = slot.finished_goals.get(goal_id)
        if existing_finished is not None:
            if existing_finished.start_req_id == req_id:
                ack: dict[str, Any] = {
                    "type": "ack",
                    "actor": actor_name,
                    "id": req_id,
                    "ok": True,
                    "goal_id": goal_id,
                    "goal_status": existing_finished.status,
                }
                if existing_finished.reason is not None:
                    ack["reason"] = existing_finished.reason
                self._emit(conn_id, ack)
                return
            self._emit_reject_ack(conn_id, actor_name, req_id, "id_conflict")
            return

        cached = self._dedup_lookup(slot, req_id, now)
        if cached is not None:
            self._emit(conn_id, copy.deepcopy(cached))
            return
        if req_id in slot.in_flight:
            return
        if len(slot.in_flight) >= self._max_in_flight_per_actor:
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "malformed",
                {"message": "too many in-flight requests"},
            )
            return
        if (len(slot.pending_goals) + len(slot.active_goals)) >= self._max_active_goals_per_actor:
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "malformed",
                {"message": "too many active or pending goals"},
            )
            return

        action = msg.get("action")
        if not isinstance(action, str) or not action:
            self._emit_reject_ack(conn_id, actor_name, req_id, "malformed")
            return

        adef = self._actor_action_defs(slot).get(action)
        if adef is None or adef.kind != "goal":
            self._emit_reject_ack(conn_id, actor_name, req_id, "unknown_action")
            return

        if action not in slot.exposed.actions:
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "not_controllable",
                {"exposed_name": slot.exposed.name, "actions": list(slot.exposed.actions)},
            )
            return

        if "params" not in msg or not isinstance(msg["params"], dict):
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "invalid_params",
                {"param_path": "params", "message": "params must be an object"},
            )
            return

        assert adef.params is not None
        ok, param_path, err_msg = validate_params_value(adef.params, msg["params"], path="params")
        if not ok:
            extra: dict[str, Any] = {"param_path": param_path or "params"}
            if err_msg:
                extra["message"] = err_msg
            self._emit_reject_ack(conn_id, actor_name, req_id, "invalid_params", extra)
            return

        if adef.strict_seq:
            state_seq = msg.get("state_seq")
            if (
                not isinstance(state_seq, int)
                or isinstance(state_seq, bool)
                or state_seq != slot.current_seq
            ):
                self._emit_reject_ack(
                    conn_id,
                    actor_name,
                    req_id,
                    "seq_stale",
                    {"current_seq": slot.current_seq},
                )
                return

        params_copy = copy.deepcopy(msg["params"])
        slot.pending_goals[goal_id] = GoalInstance(
            actor=actor_name,
            goal_id=goal_id,
            action=action,
            params=params_copy,
            start_req_id=req_id,
            status="running",
        )
        slot.in_flight[req_id] = _InFlightRequest(
            req_id=req_id, conn_id=conn_id, kind="goal.start", goal_id=goal_id
        )
        slot.pending_goal_starts.append(
            GoalStartCommand(req_id=req_id, goal_id=goal_id, action=action, params=params_copy)
        )

    def _handle_net_goal_cancel(self, conn_id: str, msg: dict[str, Any], now: int) -> None:
        # Spec 7.5: goal.cancel is EXEMPT from exposed gate and strict_seq
        req_id = msg.get("id")
        slot, actor_name, actor_err = self._resolve_actor(conn_id, msg)
        if not isinstance(req_id, str) or not req_id or len(req_id) > self._max_id_length or actor_name is None:
            self._emit_error(conn_id, actor_err or "malformed")
            return
        if actor_err is not None or slot is None:
            self._emit_reject_ack(conn_id, actor_name, req_id, actor_err or "actor_unauthorized")
            return

        cached = self._dedup_lookup(slot, req_id, now)
        if cached is not None:
            self._emit(conn_id, copy.deepcopy(cached))
            return
        if req_id in slot.in_flight:
            return
        if len(slot.in_flight) >= self._max_in_flight_per_actor:
            self._emit_reject_ack(
                conn_id,
                actor_name,
                req_id,
                "malformed",
                {"message": "too many in-flight requests"},
            )
            return

        goal_id = msg.get("goal_id")
        if not isinstance(goal_id, str) or not goal_id or len(goal_id) > self._max_id_length:
            self._emit_reject_ack(conn_id, actor_name, req_id, "malformed")
            return

        active = slot.active_goals.get(goal_id)
        if active is not None:
            slot.in_flight[req_id] = _InFlightRequest(
                req_id=req_id, conn_id=conn_id, kind="goal.cancel", goal_id=goal_id
            )
            slot.pending_goal_cancels.append(
                GoalCancelCommand(req_id=req_id, goal_id=goal_id, action=active.action)
            )
            return

        pending = slot.pending_goals.get(goal_id)
        if pending is not None:
            slot.in_flight[req_id] = _InFlightRequest(
                req_id=req_id, conn_id=conn_id, kind="goal.cancel", goal_id=goal_id
            )
            slot.pending_goal_cancels.append(
                GoalCancelCommand(req_id=req_id, goal_id=goal_id, action=pending.action)
            )
            return

        finished = slot.finished_goals.get(goal_id)
        if finished is not None:
            ack: dict[str, Any] = {
                "type": "ack",
                "actor": actor_name,
                "id": req_id,
                "ok": True,
                "goal_id": goal_id,
                "goal_status": finished.status,
            }
            if finished.reason is not None:
                ack["reason"] = finished.reason
            slot.dedup[req_id] = (now, copy.deepcopy(ack))
            slot.dedup.move_to_end(req_id)
            self._emit(conn_id, ack)
            return

        # Spec 7.5: non-existent goal -> ok: true, code: "noop", no goal_status, NOT cached
        self._emit(
            conn_id,
            {
                "type": "ack",
                "actor": actor_name,
                "id": req_id,
                "ok": True,
                "code": "noop",
            },
        )

    def _handle_net_thought(self, conn_id: str, msg: dict[str, Any], now: int) -> None:
        """Handle upstream actor monologue (`thought` extension, no ack, warn on reserved '$thought')."""
        slot, actor_name, actor_err = self._resolve_actor(conn_id, msg)
        if actor_name is None:
            self._emit_error(conn_id, actor_err or "malformed")
            return
        if actor_err is not None or slot is None:
            self._record_warn(conn_id, actor_name, "$thought", actor_err or "actor_unauthorized", now)
            return
        if not self._allow_thoughts:
            self._record_warn(
                conn_id,
                actor_name,
                "$thought",
                "extension_disabled",
                now,
                {"message": "thought extension is disabled"},
            )
            return

        text = msg.get("text")
        if not isinstance(text, str) or not text:
            self._record_warn(
                conn_id,
                actor_name,
                "$thought",
                "invalid_params",
                now,
                {"param_path": "text", "message": "thought text must be a non-empty string"},
            )
            return
        if len(text) > self._max_thought_length:
            self._record_warn(
                conn_id,
                actor_name,
                "$thought",
                "invalid_params",
                now,
                {
                    "param_path": "text",
                    "message": f"thought text exceeds max_thought_length ({self._max_thought_length})",
                },
            )
            return

        ref_id = msg.get("ref_id")
        if ref_id is not None and (not isinstance(ref_id, str) or not ref_id or len(ref_id) > self._max_id_length):
            self._record_warn(
                conn_id,
                actor_name,
                "$thought",
                "invalid_params",
                now,
                {"param_path": "ref_id", "message": f"ref_id must be a non-empty string <= {self._max_id_length} chars"},
            )
            return

        raw_seq = msg.get("seq")
        if raw_seq is not None:
            if not isinstance(raw_seq, int) or isinstance(raw_seq, bool) or raw_seq < 0 or raw_seq > 10**18:
                self._record_warn(
                    conn_id,
                    actor_name,
                    "$thought",
                    "invalid_params",
                    now,
                    {"param_path": "seq", "message": "seq must be a non-negative integer <= 10^18"},
                )
                return
            effective_seq = raw_seq
        else:
            effective_seq = slot.current_seq

        thought = ThoughtMessage(
            actor=actor_name,
            text=text,
            emitted_ms=now,
            ref_id=ref_id,
            seq=effective_seq,
        )
        self._thoughts.append(thought)
        self._enqueue_omniscient_thought(thought, now)

    # ── Local physical device handlers (same gate & validation, no wire ack) ──

    def _handle_local_act(self, actor: str, action: str, params: dict[str, Any]) -> None:
        slot = self._slots.get(actor)
        if slot is None or slot.retired:
            return
        adef = self._actor_action_defs(slot).get(action)
        if adef is None or adef.kind != "act":
            return
        if action not in slot.exposed.actions:
            cb = getattr(slot.local_backend, "on_local_rejected", None) if slot.local_backend is not None else None
            if callable(cb):
                cb(actor, action, "not_controllable")
            return
        assert adef.params is not None
        ok, _, _ = validate_params_value(adef.params, params, path="params")
        if not ok:
            return
        slot.pending_acts.append(ActCommand(req_id=None, action=action, params=params, source="local"))

    def _handle_local_signal(self, actor: str, action: str, value: Any) -> None:
        slot = self._slots.get(actor)
        if slot is None or slot.retired:
            return
        cb = getattr(slot.local_backend, "on_local_rejected", None) if slot.local_backend is not None else None
        adef = self._actor_action_defs(slot).get(action)
        if adef is None or adef.kind != "signal":
            if callable(cb):
                cb(actor, action, "unknown_action")
            return
        if action not in slot.exposed.actions:
            if callable(cb):
                cb(actor, action, "not_controllable")
            return
        val, err = _validate_signal_value(adef, value)
        if err is not None:
            if callable(cb):
                cb(actor, action, "invalid_params")
            return
        if adef.mode == "delta":
            slot.deltas.setdefault(action, []).append(val)
        else:
            # Local physical device does not use ttl_ms leases (Spec 7.3.1)
            slot.signals[action] = _SignalRuntime(value=val, expires_at_ms=None)

    # ── Dedup & finished_goals eviction ───────────────────────────────────

    def _dedup_lookup(self, slot: _ActorSlot, req_id: str, now: int) -> dict[str, Any] | None:
        self._evict_dedup(slot, now)
        entry = slot.dedup.get(req_id)
        if entry is None:
            return None
        return entry[1]

    def _evict_dedup(self, slot: _ActorSlot, now: int) -> None:
        cutoff = now - self._dedup_window_ms
        while slot.dedup:
            oldest_key, (ts, _) = next(iter(slot.dedup.items()))
            if ts < cutoff or len(slot.dedup) > self._dedup_max_entries:
                slot.dedup.pop(oldest_key)
            else:
                break

    def _evict_finished_goals(self, slot: _ActorSlot, now: int) -> None:
        cutoff = now - self._dedup_window_ms
        while slot.finished_goals:
            oldest_gid, goal = next(iter(slot.finished_goals.items()))
            if (
                (goal.finished_at_ms is not None and goal.finished_at_ms < cutoff)
                or len(slot.finished_goals) > self._dedup_max_entries
            ):
                slot.finished_goals.pop(oldest_gid)
            else:
                break
