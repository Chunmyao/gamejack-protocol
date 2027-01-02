"""GameJack v2 reference implementation (In/Out kernel + shared GJ API types)."""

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
    "TERMINAL_GOAL_STATUSES",
    "ActCommand",
    "ActionDef",
    "ActorEvent",
    "ActorSpec",
    "ExposedState",
    "GJHostProtocol",
    "GameJackInHost",
    "GoalCancelCommand",
    "GoalInstance",
    "GoalStartCommand",
    "LocalBackendCallback",
    "OutPipeline",
    "OutboundRecord",
    "validate_exposed_name",
    "validate_params_schema_def",
    "validate_params_value",
    "validate_player_state",
]
