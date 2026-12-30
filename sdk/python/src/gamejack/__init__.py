"""GameJack (GJ) v1.0 developer-facing Python SDK."""

from __future__ import annotations

from gamejack.adapter import GameAdapter, create_server, serve
from gamejack.check import run_v10_conformance, validate_v10_frame
from gamejack.client import GameJackClient
from gamejack.mcp import GameJackMCPServer
from gamejack.protocol import PROTOCOL_VERSION, normalize_frame, validate_params
from gamejack.server import GameJackServer

__all__ = [
    "PROTOCOL_VERSION",
    "GameAdapter",
    "GameJackClient",
    "GameJackMCPServer",
    "GameJackServer",
    "create_server",
    "normalize_frame",
    "run_v10_conformance",
    "serve",
    "validate_params",
    "validate_v10_frame",
]
