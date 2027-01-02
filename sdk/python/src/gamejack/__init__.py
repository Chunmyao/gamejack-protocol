"""GameJack (GJ) developer-facing Python SDK."""

from __future__ import annotations

from .agent_backend import PROTOCOL_VERSION, AgentBackend, AuthVerifier, ThreadedAgentBackend, loads_strict
from .check import probe_protocol_version, run_conformance, validate_frame
from .client import GameJackClient, validate_handoff_target
from .discovery import (
    default_registry_dir,
    is_pid_alive,
    list_live_instances,
    register_instance,
    unregister_instance,
)
from .host_in import GameJackInHost
from .out_pipeline import (
    OutPipeline,
    OutboundRecord,
    validate_exposed_name,
    validate_omniscient_state,
    validate_player_state,
)
from .params import ALLOWED_SCHEMA_KEYWORDS, validate_params_schema_def, validate_params_value
from .types import (
    TERMINAL_GOAL_STATUSES,
    ActCommand,
    ActionDef,
    ActorEvent,
    ActorSpec,
    AuthResult,
    ExposedState,
    GJHostProtocol,
    GoalCancelCommand,
    GoalInstance,
    GoalStartCommand,
    LocalBackendCallback,
    ReleasePolicy,
    SpectatorMode,
    SpectatorView,
    ThoughtMessage,
)

__all__ = [
    "ALLOWED_SCHEMA_KEYWORDS",
    "PROTOCOL_VERSION",
    "TERMINAL_GOAL_STATUSES",
    "ActCommand",
    "ActionDef",
    "ActorEvent",
    "ActorSpec",
    "AgentBackend",
    "AuthResult",
    "AuthVerifier",
    "ExposedState",
    "GJHostProtocol",
    "GameJackClient",
    "GameJackInHost",
    "GoalCancelCommand",
    "GoalInstance",
    "GoalStartCommand",
    "LocalBackendCallback",
    "OutPipeline",
    "OutboundRecord",
    "ReleasePolicy",
    "SpectatorMode",
    "SpectatorView",
    "ThoughtMessage",
    "ThreadedAgentBackend",
    "default_registry_dir",
    "is_pid_alive",
    "list_live_instances",
    "loads_strict",
    "probe_protocol_version",
    "register_instance",
    "run_conformance",
    "unregister_instance",
    "validate_exposed_name",
    "validate_frame",
    "validate_handoff_target",
    "validate_omniscient_state",
    "validate_params_schema_def",
    "validate_params_value",
    "validate_player_state",
]
