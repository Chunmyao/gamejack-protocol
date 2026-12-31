"""Shared async GameJack v1.0 WebSocket + HTTP client."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
import uuid
from typing import Any
from urllib.parse import urlparse

import websockets

from gamejack.protocol import PROTOCOL_VERSION, normalize_frame


def _is_loopback_uri(uri: str) -> bool:
    host = (urlparse(uri).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


class GameJackClient:
    """Async client for GameJack v1.0 WS control plane + same-port HTTP data plane."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self._ws: Any = None
        self.seat: str | None = None
        self.token: str | None = None
        self.role: str = "player"
        self.view: str | None = None
        self.game: str | None = None
        self.rules: str = ""
        self.capabilities: dict[str, Any] = {}
        self.last_frame: dict[str, Any] | None = None
        self.last_seq: int = 0

    @property
    def http_base_url(self) -> str:
        parsed = urlparse(self.uri)
        scheme = "https" if parsed.scheme == "wss" else "http"
        return f"{scheme}://{parsed.netloc}"

    def _reset_state(self) -> None:
        self.seat = None
        self.token = None
        self.role = "player"
        self.view = None
        self.game = None
        self.rules = ""
        self.capabilities = {}
        self.last_frame = None
        self.last_seq = 0

    async def connect(
        self,
        *,
        name: str = "GJ-Client",
        token: str | None = None,
        role: str = "player",
        view: str | None = None,
        seat: str | None = None,
        v: str = PROTOCOL_VERSION,
        timeout: float = 5.0,
        max_size: int | None = 8 * 1024 * 1024,
    ) -> dict[str, Any]:
        await self.close()
        ws_kwargs: dict[str, Any] = {"max_size": max_size}
        if _is_loopback_uri(self.uri):
            ws_kwargs["proxy"] = None
        self._ws = await asyncio.wait_for(websockets.connect(self.uri, **ws_kwargs), timeout=timeout)
        join_msg: dict[str, Any] = {"type": "join", "v": v}
        if name:
            join_msg["name"] = name
        if token:
            join_msg["token"] = token
        if role != "player":
            join_msg["role"] = role
        if view is not None:
            join_msg["view"] = view
        if seat is not None:
            join_msg["seat"] = seat
        await self._ws.send(json.dumps(join_msg))
        reply = json.loads(await asyncio.wait_for(self._ws.recv(), timeout=timeout))
        if reply.get("type") == "joined":
            self.seat = reply.get("seat")
            self.token = reply.get("token") or token
            self.role = reply.get("role", "player")
            self.view = reply.get("view")
            self.game = reply.get("game")
            self.rules = reply.get("rules", "")
            self.capabilities = reply.get("capabilities") or {}
        return reply

    async def recv(self, timeout: float = 5.0) -> dict[str, Any]:
        raw = await asyncio.wait_for(self._ws.recv(), timeout=timeout)
        msg = json.loads(raw)
        if msg.get("type") == "frame":
            norm = normalize_frame(msg, default_seat=self.seat)
            self.last_frame = norm
            self.last_seq = norm["seq"]
            return norm
        return msg

    async def recv_frame(self, timeout: float = 5.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError("Timed out waiting for GameJack frame.")
            msg = await self.recv(timeout=remaining)
            if msg.get("type") == "frame":
                return msg
            if msg.get("type") == "error":
                raise RuntimeError(f"GameJack error ({msg.get('code')}): {msg.get('message')}")

    async def drain_frames(self, max_drain: int = 32) -> dict[str, Any] | None:
        """Consume already-buffered frames so `last_frame` reflects the newest pushed state."""
        for _ in range(max_drain):
            try:
                await self.recv(timeout=0.01)
            except (asyncio.TimeoutError, TimeoutError):
                break
        return self.last_frame

    async def act(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        *,
        action_id: str | None = None,
        seq: int | None = None,
        omit_seq: bool = False,
        thought: str | None = None,
        intent: str | None = None,
        include_token: bool = False,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        aid = action_id or f"act_{uuid.uuid4().hex}"
        payload: dict[str, Any] = {
            "type": "action",
            "id": aid,
            "name": name,
        }
        if not omit_seq:
            payload["seq"] = self.last_seq if seq is None else seq
        if params:
            payload["params"] = params
        if thought is not None:
            payload["thought"] = thought
        if intent is not None:
            payload["intent"] = intent
        if include_token and self.token:
            payload["token"] = self.token
        await self._ws.send(json.dumps(payload))
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"Timed out waiting for ack of action '{aid}'.")
            msg = await self.recv(timeout=remaining)
            if msg.get("type") == "ack" and msg.get("id") == aid:
                return msg
            if msg.get("type") == "error":
                raise RuntimeError(f"GameJack error ({msg.get('code')}): {msg.get('message')}")

    async def sync(self, *, timeout: float = 5.0) -> dict[str, Any]:
        await self._ws.send(json.dumps({"type": "sync"}))
        return await self.recv_frame(timeout=timeout)

    async def reset(self, *, seed: int | str | None = None, timeout: float = 5.0) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": "reset"}
        if seed is not None:
            payload["seed"] = seed
        await self._ws.send(json.dumps(payload))
        return await self.recv_frame(timeout=timeout)

    async def http_get(self, path: str, *, token: str | None = None) -> tuple[int, dict[str, str], bytes]:
        """Fetch from same-port HTTP data plane using `Authorization: Bearer <token>`."""
        url = f"{self.http_base_url}{path}"
        headers: dict[str, str] = {}
        auth_tok = token if token is not None else self.token
        if auth_tok:
            headers["Authorization"] = f"Bearer {auth_tok}"

        bypass_proxy = _is_loopback_uri(self.uri)

        def _do_request() -> tuple[int, dict[str, str], bytes]:
            req = urllib.request.Request(url, headers=headers, method="GET")
            opener = (
                urllib.request.build_opener(urllib.request.ProxyHandler({}))
                if bypass_proxy
                else urllib.request.build_opener()
            )
            try:
                with opener.open(req, timeout=5.0) as resp:
                    return resp.status, dict(resp.headers.items()), resp.read()
            except urllib.error.HTTPError as exc:
                return exc.code, dict(exc.headers.items()), exc.read()

        return await asyncio.to_thread(_do_request)

    async def http_post(
        self,
        path: str,
        payload: Any,
        *,
        token: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Send JSON `POST` to same-port HTTP plane using `Authorization: Bearer <token>`."""
        url = f"{self.http_base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        auth_tok = token if token is not None else self.token
        if auth_tok:
            headers["Authorization"] = f"Bearer {auth_tok}"

        bypass_proxy = _is_loopback_uri(self.uri)

        def _do_request() -> tuple[int, dict[str, str], bytes]:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            opener = (
                urllib.request.build_opener(urllib.request.ProxyHandler({}))
                if bypass_proxy
                else urllib.request.build_opener()
            )
            try:
                with opener.open(req, timeout=5.0) as resp:
                    return resp.status, dict(resp.headers.items()), resp.read()
            except urllib.error.HTTPError as exc:
                return exc.code, dict(exc.headers.items()), exc.read()

        return await asyncio.to_thread(_do_request)

    async def __aenter__(self) -> GameJackClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if self._ws is not None:
            ws = self._ws
            self._ws = None
            try:
                await asyncio.wait_for(ws.close(), timeout=2.0)
            except Exception:
                pass
        self._reset_state()
