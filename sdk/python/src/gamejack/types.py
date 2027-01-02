"""Core data types for GameJack (GJ API & Backend API)."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, Sequence

ActionKind = Literal["act", "signal", "goal"]
SignalMode = Literal["state", "delta"]
SignalValueType = Literal["number", "bool", "vec2", "vec3"]
AllowedBackends = Literal["local", "agent", "any"]
ActorEventType = Literal["joined", "reconnected", "disconnected", "left", "sync_requested"]
GoalStatus = Literal["running", "succeeded", "failed", "cancelled"]
SpectatorMode = Literal["public", "omniscient"]
ReleasePolicy = Literal["live", "delayed", "post_match"]

TERMINAL_GOAL_STATUSES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})


@dataclass(frozen=True)
class ActionDef:
    """Normalized action definition (wire <-> internal mapping per spec 6.5)."""

    name: str
    kind: ActionKind
    description: str
    params: dict[str, Any] | None = None
    destructive: bool = False
    mode: SignalMode | None = None
    default_value: Any = None
    max_ttl_ms: int = 5000
    strict_seq: bool = False
    value_type: SignalValueType | None = None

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

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind,
            "description": self.description,
        }
        if self.kind in ("act", "goal"):
            out["params"] = copy.deepcopy(self.params)
            if self.strict_seq:
                out["strict_seq"] = True
            if self.destructive:
                out["destructive"] = True
        elif self.kind == "signal":
            out["mode"] = self.mode
            if self.value_type is not None:
                out["value_type"] = self.value_type
            if self.mode == "state":
                out["default"] = self.resolved_default()
                out["max_ttl_ms"] = self.max_ttl_ms
            if self.destructive:
                out["destructive"] = True
        return out


@dataclass(frozen=True)
class ActorSpec:
    """Actor slot declaration passed to host.declare_actors()."""

    actor: str
    allowed_backends: AllowedBackends = "any"


@dataclass(frozen=True)
class ActorEvent:
    """Actor lifecycle event returned by host.poll_actor_events()."""

    type: ActorEventType
    actor: str
    reason: str | None = None


@dataclass(frozen=True)
class ExposedState:
    """Current exposed gate for an actor."""

    name: str
    actions: tuple[str, ...]
    deadline_ms: int | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "actions": list(self.actions)}
        if self.deadline_ms is not None:
            out["deadline_ms"] = self.deadline_ms
        return out


@dataclass(frozen=True)
class ActCommand:
    """Validated discrete act delivered to game logic via host.poll_acts()."""

    req_id: str | None  # None for local physical device acts
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    source: Literal["agent", "local"] = "agent"


@dataclass(frozen=True)
class GoalStartCommand:
    """Validated goal.start delivered to game logic via host.poll_goal_starts()."""

    req_id: str
    goal_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GoalCancelCommand:
    """Validated goal.cancel delivered to game logic via host.poll_goal_cancels()."""

    req_id: str
    goal_id: str
    action: str


@dataclass
class GoalInstance:
    """Tracked goal instance owned by an actor."""

    actor: str
    goal_id: str
    action: str
    params: dict[str, Any]
    start_req_id: str
    status: GoalStatus = "running"
    reason: str | None = None
    progress: float | None = None
    finished_at_ms: int | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "goal_id": self.goal_id,
            "action": self.action,
            "status": self.status,
        }
        if self.status == "running" and self.progress is not None:
            out["progress"] = self.progress
        if self.status != "running" and self.reason is not None:
            out["reason"] = self.reason
        return out


@dataclass(frozen=True)
class AuthResult:
    """Authorization verdict returned by an `AgentBackend` auth verifier callback."""

    ok: bool
    allowed_roles: tuple[str, ...] = ("actor", "spectator")
    allow_omniscient: bool = False
    actors: tuple[str, ...] | None = None
    code: str = "auth_failed"
    schemes: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ThoughtMessage:
    """Actor upstream monologue recorded via the `thought` extension."""

    actor: str
    text: str
    emitted_ms: int
    ref_id: str | None = None
    seq: int | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": "thought_event",
            "actor": self.actor,
            "text": self.text,
            "emitted_ms": self.emitted_ms,
        }
        if self.seq is not None:
            out["seq"] = self.seq
        if self.ref_id is not None:
            out["ref_id"] = self.ref_id
        return out


@dataclass(frozen=True)
class SpectatorView:
    """Effective spectator view contract advertised in `joined.spectator_view`."""

    mode: SpectatorMode = "public"
    release_policy: ReleasePolicy = "live"
    delay_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "release_policy": self.release_policy,
            "delay_ms": self.delay_ms,
        }


class LocalBackendCallback(Protocol):
    """Minimal callback interface for local physical device backends."""

    def on_reset_signal(self, actor: str, action: str) -> None: ...


class GJHostProtocol(Protocol):
    """Minimal GameJack GJ API surface for game code."""

    def register_actions(self, action_defs: dict[str, dict[str, Any]]) -> None: ...

    def declare_actors(self, actor_specs: Sequence[ActorSpec]) -> None: ...

    def tick(self, dt_ms: int) -> None: ...

    def poll_actor_events(self) -> list[ActorEvent]: ...

    def poll_acts(self, actor: str) -> list[ActCommand]: ...

    def set_exposed(
        self,
        actor: str,
        name: str,
        actions: Sequence[str],
        deadline_ms: int | None = None,
    ) -> None: ...

    def emit_frame(
        self,
        actor: str,
        state: dict[str, Any],
        goals: Sequence[dict[str, Any]] | None = None,
    ) -> None: ...

    def emit_ack(
        self,
        actor: str,
        req_id: str,
        ok: bool,
        code: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None: ...

    def trigger_haptic_pulse(
        self,
        actor: str,
        low_freq: float,
        high_freq: float,
        duration_ms: int,
    ) -> None: ...

    def clear_haptics(self, actor: str) -> None: ...

    def advance_seq(self, actor: str) -> int: ...
