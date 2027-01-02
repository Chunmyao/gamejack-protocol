"""Async client for GameJack Protocol (`GameJackClient`)."""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import socket
import time
import uuid
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

import websockets

from .agent_backend import PROTOCOL_VERSION, loads_strict

_UNSET: Any = object()
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"})


def _is_loopback_uri(uri: str) -> bool:
    host = (urlparse(uri).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _assert_public_global_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, target_uri: str) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        not ip.is_global
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_multicast
    ):
        raise ValueError(f"Remote handoff to non-public IP {ip} refused: {target_uri!r}")


def validate_handoff_target(
    source_uri: str,
    target_uri: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
    resolve_dns: bool = True,
) -> None:
    """Validate a `handoff` target URI against anti-SSRF and transport redlines (Spec 11.9).

    - Rejects non-WebSocket schemes or missing hostnames.
    - Forbids remote (non-loopback) servers from redirecting to cleartext `ws://`, loopback,
      private/link-local/CGNAT/unspecified/non-global IPs (including after DNS resolution).
    - Fails closed if DNS resolution fails for a remote target when `resolve_dns=True`.
    - Enforces optional `allowed_hosts` whitelist for cross-host jumps; callers accepting
      handoffs from untrusted remote servers should pass `allowed_hosts` explicitly.
    - Note: standard WebSocket dialing performs a second DNS lookup after validation, so
      deployments exposed to hostile DNS should combine `allowed_hosts` with pinned egress.
    """
    parsed_target = urlparse(target_uri)
    if parsed_target.scheme not in ("ws", "wss") or not parsed_target.hostname:
        raise ValueError(f"Invalid handoff target_uri: {target_uri!r}")

    target_host = parsed_target.hostname.lower()
    source_is_loopback = _is_loopback_uri(source_uri)

    if not source_is_loopback:
        if parsed_target.scheme != "wss":
            raise ValueError(f"Remote handoff must use wss://, refused {target_uri!r}")
        if target_host in _LOOPBACK_HOSTS or target_host.endswith(".localhost"):
            raise ValueError(f"Remote handoff to loopback address refused: {target_uri!r}")
        try:
            ip = ipaddress.ip_address(target_host)
        except ValueError:
            ip = None
        if ip is not None:
            _assert_public_global_ip(ip, target_uri)
        elif resolve_dns:
            port = parsed_target.port or 443
            try:
                infos = socket.getaddrinfo(target_host, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise ValueError(f"Failed to resolve remote handoff host {target_host!r}: {exc}") from exc
            if not infos:
                raise ValueError(f"Remote handoff host {target_host!r} resolved to no addresses")
            for info in infos:
                resolved_ip_str = str(info[4][0]).split("%", 1)[0]
                resolved_ip = ipaddress.ip_address(resolved_ip_str)
                _assert_public_global_ip(resolved_ip, target_uri)

    if allowed_hosts is not None:
        whitelist = {h.lower() for h in allowed_hosts}
        if target_host not in whitelist:
            raise ValueError(f"Handoff target host {target_host!r} is not in allowed_hosts")


class GameJackClient:
    """Async WebSocket client speaking GameJack Protocol."""

    def __init__(self, uri: str, *, max_handoffs_per_minute: int = 3) -> None:
        self.uri = uri
        self._ws: Any = None
        self.session_id: str | None = None
        self.role: str = "actor"
        self.spectator_view: dict[str, Any] | None = None
        self.game: dict[str, str] | None = None
        self.actors: list[dict[str, Any]] = []
        self.action_defs: dict[str, dict[str, Any]] = {}
        self.actor_action_defs: dict[str, dict[str, dict[str, Any]]] = {}
        self.capabilities: dict[str, bool] = {}
        self.limits: dict[str, int] = {}
        self.tokens: dict[str, str] = {}
        self.current_seq: dict[str, int] = {}
        self.last_frame: dict[str, dict[str, Any]] = {}
        self._max_handoffs_per_minute = max(1, int(max_handoffs_per_minute))
        self._handoff_timestamps: list[float] = []
        self._handoff_received_at: dict[tuple[str, str], float] = {}

    async def __aenter__(self) -> GameJackClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _ = (exc_type, exc, tb)
        await self.close()

    def _reset_session(self) -> None:
        self.session_id = None
        self.role = "actor"
        self.spectator_view = None
        self.game = None
        self.actors = []
        self.action_defs = {}
        self.actor_action_defs = {}
        self.capabilities = {}
        self.limits = {}
        self.tokens = {}
        self.current_seq = {}
        self.last_frame = {}
        self._handoff_received_at = {}

    async def connect(
        self,
        *,
        client_info: dict[str, str] | None = None,
        token: str | None = None,
        tokens: list[str] | None = None,
        count: int | None = None,
        role: str | None = None,
        extensions: Iterable[str] | None = None,
        auth: dict[str, str] | None = None,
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
        if auth is not None:
            join_msg["auth"] = dict(auth)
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

        try:
            await self._ws.send(json.dumps(join_msg, ensure_ascii=False, allow_nan=False))
            reply = loads_strict(await asyncio.wait_for(self._ws.recv(), timeout=timeout))
            if not isinstance(reply, dict):
                raise ValueError("Expected JSON object in join reply")
        except Exception:
            await self.close()
            raise
        if reply.get("type") == "joined":
            if reply.get("v") != PROTOCOL_VERSION:
                await self.close()
                raise ValueError(f"Unsupported joined protocol version: {reply.get('v')!r}")
            reply_role = str(reply.get("role") or "actor")
            reply_actors = list(reply.get("actors", ()))
            if role == "spectator" and (reply_role != "spectator" or reply_actors):
                await self.close()
                raise ValueError(
                    f"Server did not honor spectator join (role={reply_role!r}, actors={len(reply_actors)})"
                )
            if role != "spectator" and (reply_role == "spectator" or not reply_actors):
                await self.close()
                raise ValueError(
                    f"Server returned invalid actor joined payload (role={reply_role!r}, actors={len(reply_actors)})"
                )
            self.session_id = reply.get("session_id")
            self.role = reply_role
            self.spectator_view = reply.get("spectator_view")
            self.game = reply.get("game")
            self.actors = reply_actors
            self.action_defs = copy.deepcopy(dict(reply.get("action_defs", {})))
            self.actor_action_defs = {}
            for a in self.actors:
                aname = a["actor"]
                if isinstance(a.get("action_defs"), dict):
                    self.actor_action_defs[aname] = copy.deepcopy(a["action_defs"])
                else:
                    self.actor_action_defs[aname] = copy.deepcopy(self.action_defs)
            if len(self.actors) == 1:
                self.action_defs = copy.deepcopy(self.actor_action_defs[self.actors[0]["actor"]])
            self.capabilities = dict(reply.get("capabilities", {}))
            self.limits = dict(reply.get("limits", {}))
            self.tokens = {a["actor"]: a["token"] for a in self.actors}
            self.current_seq = {a["actor"]: int(a["current_seq"]) for a in self.actors}
            self.last_frame = {}
        else:
            await self.close()
        return reply

    def get_action_defs(self, actor: str | None = None) -> dict[str, dict[str, Any]]:
        """Return effective action definitions for `actor` (falling back to session `action_defs`)."""
        if actor is not None and actor in self.actor_action_defs:
            return self.actor_action_defs[actor]
        if len(self.actor_action_defs) == 1:
            return next(iter(self.actor_action_defs.values()))
        return self.action_defs

    def _apply_actions_updated(self, msg: dict[str, Any]) -> None:
        actor = msg.get("actor")
        if not isinstance(actor, str) or not actor:
            return
        replace = bool(msg.get("replace", False))
        upsert = msg.get("upsert") if isinstance(msg.get("upsert"), dict) else {}
        remove = msg.get("remove") if isinstance(msg.get("remove"), list) else []
        current = {} if replace else copy.deepcopy(self.actor_action_defs.get(actor, self.action_defs))
        if not replace:
            for name in remove:
                if isinstance(name, str):
                    current.pop(name, None)
        for name, definition in upsert.items():
            if isinstance(name, str) and isinstance(definition, dict):
                current[name] = copy.deepcopy(definition)
        self.actor_action_defs[actor] = current
        seq = msg.get("current_seq")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0:
            prev = self.current_seq.get(actor)
            if prev is None or seq >= prev:
                self.current_seq[actor] = seq
        if len(self.actors) == 1 and self.actors[0].get("actor") == actor:
            self.action_defs = copy.deepcopy(current)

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
            msg = loads_strict(raw)
            if not isinstance(msg, dict):
                raise ValueError("Expected JSON object message from server")
            mtype = msg.get("type")
            if mtype == "frame":
                actor = msg.get("actor")
                seq = msg.get("seq")
                if isinstance(actor, str) and isinstance(seq, int) and not isinstance(seq, bool):
                    prev = self.current_seq.get(actor)
                    if prev is not None and seq < prev:
                        continue  # Discard stale frame
                    self.current_seq[actor] = seq
                    self.last_frame[actor] = msg
            elif mtype == "actions_updated":
                self._apply_actions_updated(msg)
            elif mtype == "handoff":
                actor = msg.get("actor")
                t_uri = msg.get("target_uri")
                if isinstance(actor, str) and isinstance(t_uri, str):
                    self._handoff_received_at[(actor, t_uri)] = time.monotonic()
            return msg

    async def send_raw(self, payload: dict[str, Any] | str) -> None:
        assert self._ws is not None, "Client is not connected"
        data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, allow_nan=False)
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

    async def thought(
        self,
        text: str,
        *,
        ref_id: str | None = None,
        seq: int | None = None,
        actor: str | None = None,
    ) -> None:
        """Send an upstream monologue (`thought` extension, no ack)."""
        msg: dict[str, Any] = {"type": "thought", "text": text}
        if actor is not None:
            msg["actor"] = actor
        if ref_id is not None:
            msg["ref_id"] = ref_id
        if seq is not None:
            msg["seq"] = seq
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

    async def follow_handoff(
        self,
        handoff_msg: dict[str, Any],
        *,
        allowed_hosts: Iterable[str] | None = None,
        require_allowlist_for_remote: bool = False,
        client_info: dict[str, str] | None = None,
        extensions: Iterable[str] | None = None,
        timeout: float = 5.0,
        resolve_dns: bool = True,
        received_at_monotonic: float | None = None,
    ) -> tuple[GameJackClient, dict[str, Any]]:
        """Execute a Make-Before-Break `handoff` (Spec 11.9).

        Connects to `target_uri` first; only sends `leave` to the current host after the
        target handshake succeeds with `joined`. On failure or expiry, the current connection stays intact.
        """
        if handoff_msg.get("type") != "handoff":
            raise ValueError("Expected a 'handoff' message")
        target_uri = handoff_msg.get("target_uri")
        actor = handoff_msg.get("actor")
        if not isinstance(target_uri, str) or not isinstance(actor, str) or not actor:
            raise ValueError("Invalid handoff message fields")
        if self.actors and actor not in self.tokens:
            raise ValueError(f"Handoff actor {actor!r} is not bound to this client session")

        if require_allowlist_for_remote and not _is_loopback_uri(self.uri) and allowed_hosts is None:
            raise ValueError("Remote handoff requires explicit allowed_hosts")

        expires_ms = handoff_msg.get("expires_ms")
        if expires_ms is not None:
            if not isinstance(expires_ms, int) or isinstance(expires_ms, bool) or expires_ms <= 0:
                raise ValueError("Invalid handoff expires_ms")
            rec_at = (
                received_at_monotonic
                if received_at_monotonic is not None
                else self._handoff_received_at.get((actor, target_uri))
            )
            if rec_at is not None and (time.monotonic() - rec_at) * 1000.0 >= expires_ms:
                raise TimeoutError(f"Handoff ticket expired after {expires_ms} ms")

        await asyncio.wait_for(
            asyncio.to_thread(
                validate_handoff_target,
                self.uri,
                target_uri,
                allowed_hosts=allowed_hosts,
                resolve_dns=resolve_dns,
            ),
            timeout=timeout,
        )

        now = time.monotonic()
        self._handoff_timestamps = [t for t in self._handoff_timestamps if now - t < 60.0]
        if len(self._handoff_timestamps) >= self._max_handoffs_per_minute:
            raise RuntimeError(
                f"Handoff loop guard triggered: exceeded {self._max_handoffs_per_minute} handoffs in 60s"
            )

        target_client = GameJackClient(target_uri, max_handoffs_per_minute=self._max_handoffs_per_minute)
        target_client._handoff_timestamps = list(self._handoff_timestamps) + [now]
        try:
            reply = await target_client.connect(
                client_info=client_info,
                auth=handoff_msg.get("auth"),
                extensions=extensions,
                timeout=timeout,
            )
        except Exception:
            await target_client.close()
            raise

        if reply.get("type") != "joined":
            await target_client.close()
            return target_client, reply

        self._handoff_timestamps.append(now)
        if self._ws is not None:
            try:
                await self.leave(actor=actor)
            except (websockets.exceptions.ConnectionClosed, OSError):
                await self.close()
            except Exception:
                await self.close()
        return target_client, reply

    async def close(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        self._reset_session()
