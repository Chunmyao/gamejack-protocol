"""GameJack v0.1 — Lightweight MCP (stdio JSON-RPC 2.0) Bridge.

Lets any MCP-compatible AI Agent (Claude Code, Cursor, Antigravity, etc.)
play any GameJack WebSocket game through 4 generic, game-agnostic tools:
  - gamejack_join
  - gamejack_get_state
  - gamejack_act
  - gamejack_leave

Zero extra dependencies beyond Python stdlib + `websockets`.
IMPORTANT: stdout is strictly reserved for JSON-RPC 2.0 frames; all logs go
to stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections import deque
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection

from ai_driver import EVENT_WINDOW_SIZE, format_events_safely

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="[mcp-bridge] %(levelname)s %(message)s",
)
logger = logging.getLogger("gamejack.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "gamejack-mcp", "version": "0.1.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "gamejack_join",
        "description": (
            "Connect to the GameJack WebSocket server and join the active game room. "
            "Returns the initial semantic frame, safe event log, and available_actions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Optional display name for this AI agent (default: MCP-Agent).",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "gamejack_get_state",
        "description": (
            "Return the latest GameJack semantic_frame, currently legal available_actions, "
            "and safely sandboxed recent events (sliding window of up to 15 events)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "gamejack_act",
        "description": (
            "Submit a semantic_action from the latest available_actions schema. "
            "Waits for and returns the next semantic_frame from the server."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "Action name chosen strictly from available_actions.",
                },
                "params": {
                    "type": "object",
                    "description": "Optional parameters matching the chosen action's params schema.",
                },
                "thought": {
                    "type": "string",
                    "description": "Optional brief reasoning for why you chose this action (visible only to spectators).",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "gamejack_leave",
        "description": "Cleanly disconnect from the GameJack WebSocket server.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


class GameJackMCPBridge:
    """Bridges MCP stdio tool calls to a single GameJack WebSocket session."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self._ws: ClientConnection | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._seat_token: str | None = None
        self._seat_id: str | None = None
        self._latest_frame: dict[str, Any] | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=EVENT_WINDOW_SIZE)
        self._frame_seq: int = 0
        self._frame_cond = asyncio.Condition()
        self._last_error: str | None = None

    async def _recv_loop(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "semantic_frame":
                    async with self._frame_cond:
                        self._latest_frame = msg
                        for ev in msg.get("events") or []:
                            self._events.append(ev)
                        self._frame_seq += 1
                        self._frame_cond.notify_all()
                elif mtype == "error":
                    async with self._frame_cond:
                        self._last_error = str(msg.get("msg", "Unknown server error"))
                        self._frame_cond.notify_all()
        except websockets.ConnectionClosed:
            logger.info("WebSocket connection closed.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Receiver loop error: %s", exc)
        finally:
            async with self._frame_cond:
                self._frame_cond.notify_all()

    async def _wait_for_frame(self, after_seq: int, timeout: float = 5.0) -> dict[str, Any] | None:
        async def _inner() -> dict[str, Any] | None:
            async with self._frame_cond:
                await self._frame_cond.wait_for(
                    lambda: self._frame_seq > after_seq or self._last_error is not None
                )
                return self._latest_frame if self._frame_seq > after_seq else None

        try:
            return await asyncio.wait_for(_inner(), timeout=timeout)
        except TimeoutError:
            return self._latest_frame

    def _format_state_payload(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        frame = self._latest_frame
        payload: dict[str, Any] = {
            "connected": self._ws is not None,
            "seat_id": self._seat_id,
            "uri": self.uri,
            "summary_text": frame.get("summary_text") if frame else None,
            "last_action": frame.get("last_action") if frame else None,
            "available_actions": frame.get("available_actions", []) if frame else [],
            "recent_events_safe": format_events_safely(list(self._events)),
            "frame": frame,
        }
        if extra:
            payload.update(extra)
        return payload

    async def tool_join(self, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        if self._ws is not None:
            await self.tool_leave()

        name = str(args.get("name") or "MCP-Agent").strip() or "MCP-Agent"
        self._last_error = None
        self._events.clear()
        self._latest_frame = None
        self._frame_seq = 0

        try:
            ws = await websockets.connect(self.uri, proxy=None)
        except Exception as exc:
            return True, {"error": f"无法连接到 GameJack 服务端 ({self.uri}): {exc}"}

        try:
            await ws.send(json.dumps({"type": "join", "name": name}, ensure_ascii=False))
            raw_ack = await asyncio.wait_for(ws.recv(), timeout=5.0)
            ack = json.loads(raw_ack)
        except Exception as exc:
            await ws.close()
            return True, {"error": f"握手失败: {exc}"}

        if ack.get("type") != "joined":
            await ws.close()
            return True, {"error": ack.get("msg") or f"无法加入房间: {ack}"}

        self._ws = ws
        self._seat_token = ack["seat_token"]
        self._seat_id = ack["seat_id"]
        self._recv_task = asyncio.create_task(self._recv_loop(ws))

        frame = await self._wait_for_frame(after_seq=0, timeout=5.0)
        if frame is None and self._last_error:
            err = self._last_error
            await self.tool_leave()
            return True, {"error": err}

        return False, self._format_state_payload({"protocol": ack.get("protocol")})

    async def tool_get_state(self) -> tuple[bool, dict[str, Any]]:
        if self._ws is None and self._latest_frame is None:
            return True, {"error": "尚未连接 GameJack，请先调用 gamejack_join。"}
        return False, self._format_state_payload()

    async def tool_act(self, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        if self._ws is None or self._seat_token is None:
            return True, {"error": "尚未加入房间，请先调用 gamejack_join。"}
        if self._latest_frame is None:
            return True, {"error": "尚未收到 semantic_frame，请先调用 gamejack_get_state。"}

        action = args.get("action")
        params = args.get("params") if args.get("params") is not None else {}
        if not isinstance(action, str) or not action.strip():
            return True, {"error": "参数 action 必须是非空字符串。"}
        if not isinstance(params, dict):
            return True, {"error": "参数 params 必须是 JSON 对象。"}

        self._last_error = None
        seq_before = self._frame_seq
        outbound: dict[str, Any] = {
            "type": "semantic_action",
            "seat_token": self._seat_token,
            "frame_id": self._latest_frame["frame_id"],
            "action": action.strip(),
            "params": params,
        }
        raw_thought = args.get("thought")
        if isinstance(raw_thought, str) and raw_thought.strip():
            outbound["thought"] = raw_thought.strip()[:500]
        try:
            await self._ws.send(json.dumps(outbound, ensure_ascii=False))
        except Exception as exc:
            return True, {"error": f"发送动作失败: {exc}"}

        frame = await self._wait_for_frame(after_seq=seq_before, timeout=5.0)
        if frame is None and self._last_error:
            return True, {"error": self._last_error}

        return False, self._format_state_payload()

    async def tool_leave(self) -> tuple[bool, dict[str, Any]]:
        if self._recv_task is not None:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except asyncio.CancelledError:
                pass
            self._recv_task = None

        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

        self._seat_token = None
        self._seat_id = None
        return False, {"left": True, "uri": self.uri}

    async def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no id and expect no reply
        if method == "notifications/initialized" or req_id is None:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                tool_args = {}

            if tool_name == "gamejack_join":
                is_err, body = await self.tool_join(tool_args)
            elif tool_name == "gamejack_get_state":
                is_err, body = await self.tool_get_state()
            elif tool_name == "gamejack_act":
                is_err, body = await self.tool_act(tool_args)
            elif tool_name == "gamejack_leave":
                is_err, body = await self.tool_leave()
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(body, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": is_err,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _write_jsonrpc(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


async def serve_stdio(uri: str) -> None:
    bridge = GameJackMCPBridge(uri=uri)
    logger.info("GameJack MCP stdio bridge ready (target: %s)", uri)
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _write_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            if not isinstance(req, dict):
                continue

            resp = await bridge.handle_request(req)
            if resp is not None:
                _write_jsonrpc(resp)
    finally:
        await bridge.tool_leave()


def main() -> None:
    default_uri = os.environ.get("GAMEJACK_URI", "ws://127.0.0.1:8765")
    parser = argparse.ArgumentParser(description="GameJack v0.1 MCP stdio bridge")
    parser.add_argument(
        "--uri",
        default=default_uri,
        help=f"GameJack WebSocket URI (default: {default_uri})",
    )
    args = parser.parse_args()
    try:
        asyncio.run(serve_stdio(args.uri))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
