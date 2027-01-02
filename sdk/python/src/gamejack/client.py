"""Async client for GameJack Protocol (`GameJackClient`)."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

import websockets

from .agent_backend import PROTOCOL_VERSION

_UNSET: Any = object()


def _is_loopback_uri(uri: str) -> bool:
    host = (urlparse(uri).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


class GameJackClient:
    """Async WebSocket client speaking GameJack Protocol."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self._ws: Any = None
        self.session_id: str | None = None
        self.role: str = "actor"
        self.game: dict[str, str] | None = None
        self.actors: list[dict[str, Any]] = []
        self.action_defs: dict[str, dict[str, Any]] = {}
        self.capabilities: dict[str, bool] = {}
        self.limits: dict[str, int] = {}
        self.tokens: dict[str, str] = {}
        self.current_seq: dict[str, int] = {}
        self.last_frame: dict[str, dict[str, Any]] = {}

    async def __aenter__(self) -> GameJackClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _ = (exc_type, exc, tb)
        await self.close()

    def _reset_session(self) -> None:
        self.session_id = None
        self.role = "actor"
        self.game = None
        self.actors = []
        self.action_defs = {}
        self.capabilities = {}
        self.limits = {}
        self.tokens = {}
        self.current_seq = {}
        self.last_frame = {}

    async def connect(
        self,
        *,
        client_info: dict[str, str] | None = None,
        token: str | None = None,
        tokens: list[str] | None = None,
        count: int | None = None,
        role: str | None = None,
        extensions: Iterable[str] | None = None,
        origin: str | None = None,
        additional_headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Connect over WebSocket, perform `join` handshake, and return `joined` or `error`."""
        await self.close()
        ws_kwargs: dict[str, Any] = {}
        if _is_loopback_uri(self.uri):
            ws_kwargs["proxy"] = None
        if origin is not None:
            ws_kwargs["origin"] = origin
        if additional_headers is not None:
            ws_kwargs["additional_headers"] = additional_headers

        self._ws = await asyncio.wait_for(websockets.connect(self.uri, **ws_kwargs), timeout=timeout)
        join_msg: dict[str, Any] = {"type": "join", "v": PROTOCOL_VERSION}
        if client_info is not None:
            join_msg["client_info"] = client_info
        ext_list = list(extensions) if extensions is not None else []
        if role == "spectator":
            join_msg["role"] = "spectator"
            if "spectator" not in ext_list:
                ext_list.append("spectator")
            join_msg["extensions"] = ext_list
        else:
            if role is not None:
                join_msg["role"] = role
            if token is not None:
                join_msg["token"] = token
            if tokens is not None:
                join_msg["tokens"] = list(tokens)
            if count is not None:
                join_msg["count"] = count
            if extensions is not None:
                join_msg["extensions"] = ext_list

        await self._ws.send(json.dumps(join_msg, ensure_ascii=False))
        reply = json.loads(await asyncio.wait_for(self._ws.recv(), timeout=timeout))
        if reply.get("type") == "joined":
            self.session_id = reply.get("session_id")
            self.role = str(reply.get("role") or "actor")
            self.game = reply.get("game")
            self.actors = list(reply.get("actors", ()))
            self.action_defs = dict(reply.get("action_defs", {}))
            self.capabilities = dict(reply.get("capabilities", {}))
            self.limits = dict(reply.get("limits", {}))
            self.tokens = {a["actor"]: a["token"] for a in self.actors}
            self.current_seq = {a["actor"]: int(a["current_seq"]) for a in self.actors}
            self.last_frame = {}
        return reply

    async def recv(self, timeout: float = 5.0) -> dict[str, Any]:
        """Receive next JSON message; drops stale out-of-order frames per Spec 12.1."""
        assert self._ws is not None, "Client is not connected"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError("Timed out waiting for message")
            raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            msg = json.loads(raw)
            if msg.get("type") == "frame":
                actor = msg.get("actor")
                seq = msg.get("seq")
                if isinstance(actor, str) and isinstance(seq, int):
                    prev = self.current_seq.get(actor)
                    if prev is not None and seq < prev:
                        continue  # Discard stale frame
                    self.current_seq[actor] = seq
                    self.last_frame[actor] = msg
            return msg

    async def send_raw(self, payload: dict[str, Any] | str) -> None:
        assert self._ws is not None, "Client is not connected"
        data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        await self._ws.send(data)

    async def act(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        req_id: str | None = None,
        actor: str | None = None,
        state_seq: int | None = None,
    ) -> str:
        rid = req_id or f"r_{uuid.uuid4().hex[:10]}"
        msg: dict[str, Any] = {
            "type": "act",
            "id": rid,
            "action": action,
            "params": {} if params is None else params,
        }
        if actor is not None:
            msg["actor"] = actor
        if state_seq is not None:
            msg["state_seq"] = state_seq
        await self.send_raw(msg)
        return rid

    async def signal(
        self,
        action: str,
        value: Any = _UNSET,
        *,
        ttl_ms: int | None = None,
        actor: str | None = None,
    ) -> None:
        msg: dict[str, Any] = {"type": "signal", "action": action}
        if value is not _UNSET:
            msg["value"] = value
        if ttl_ms is not None:
            msg["ttl_ms"] = ttl_ms
        if actor is not None:
            msg["actor"] = actor
        await self.send_raw(msg)

    async def sync(self, actor: str | None = None) -> None:
        msg: dict[str, Any] = {"type": "sync"}
        if actor is not None:
            msg["actor"] = actor
        await self.send_raw(msg)

    async def goal_start(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        goal_id: str | None = None,
        req_id: str | None = None,
        actor: str | None = None,
        state_seq: int | None = None,
    ) -> tuple[str, str]:
        rid = req_id or f"r_{uuid.uuid4().hex[:10]}"
        gid = goal_id or f"g_{uuid.uuid4().hex[:10]}"
        msg: dict[str, Any] = {
            "type": "goal.start",
            "id": rid,
            "goal_id": gid,
            "action": action,
            "params": {} if params is None else params,
        }
        if actor is not None:
            msg["actor"] = actor
        if state_seq is not None:
            msg["state_seq"] = state_seq
        await self.send_raw(msg)
        return rid, gid

    async def goal_cancel(
        self,
        goal_id: str,
        *,
        req_id: str | None = None,
        actor: str | None = None,
    ) -> str:
        rid = req_id or f"r_{uuid.uuid4().hex[:10]}"
        msg: dict[str, Any] = {
            "type": "goal.cancel",
            "id": rid,
            "goal_id": goal_id,
        }
        if actor is not None:
            msg["actor"] = actor
        await self.send_raw(msg)
        return rid

    async def leave(self, actor: str | None = None) -> None:
        msg: dict[str, Any] = {"type": "leave"}
        if actor is not None:
            msg["actor"] = actor
        await self.send_raw(msg)

    async def close(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        self._reset_session()
