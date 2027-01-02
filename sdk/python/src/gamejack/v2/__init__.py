"""GameJack v2 reference implementation (In/Out host, AgentBackend, Client)."""

from .agent_backend import AgentBackend, PROTOCOL_MAJOR_V2, ThreadedAgentBackend, loads_strict
from .check import probe_protocol_version, run_v2_conformance, validate_v2_frame
from .client import GameJackV2Client
from .discovery import (
    default_registry_dir,
    is_pid_alive,
    list_live_instances,
    register_instance,
    unregister_instance,
)
from .host_in import GameJackInHost
from .out_pipeline import OutPipeline, OutboundRecord, validate_exposed_name, validate_player_state
from .params import ALLOWED_SCHEMA_KEYWORDS, validate_params_schema_def, validate_params_value
from .types import (
    TERMINAL_GOAL_STATUSES,
    ActCommand,
    ActionDef,
    ActorEvent,
    ActorSpec,
    ExposedState,
    GJHostProtocol,
    GoalCancelCommand,
    GoalInstance,
    GoalStartCommand,
    LocalBackendCallback,
)

__all__ = [
    "ALLOWED_SCHEMA_KEYWORDS",
    "PROTOCOL_MAJOR_V2",
    "TERMINAL_GOAL_STATUSES",
    "ActCommand",
    "ActionDef",
    "ActorEvent",
    "ActorSpec",
    "AgentBackend",
    "ExposedState",
    "GJHostProtocol",
    "GameJackInHost",
    "GameJackV2Client",
    "GoalCancelCommand",
    "GoalInstance",
    "GoalStartCommand",
    "LocalBackendCallback",
    "OutPipeline",
    "OutboundRecord",
    "ThreadedAgentBackend",
    "default_registry_dir",
    "is_pid_alive",
    "list_live_instances",
    "loads_strict",
    "probe_protocol_version",
    "register_instance",
    "run_v2_conformance",
    "unregister_instance",
    "validate_exposed_name",
    "validate_params_schema_def",
    "validate_params_value",
    "validate_player_state",
    "validate_v2_frame",
]
