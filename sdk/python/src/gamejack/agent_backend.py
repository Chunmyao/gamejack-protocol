"""GameJack Protocol WebSocket Agent Backend (`AgentBackend`).

Implements the network plug attached to `GameJackInHost`:
- Default loopback-only listener (`127.0.0.1` / `::1`) with fail-closed `Origin` whitelist
- Strict JSON decoding rejecting `NaN` / `Infinity` / `-Infinity`
- WebSocket heartbeat (`ping_interval=15`, `ping_timeout=10`) & `max_message_size` enforcement
- Full Session state machine (`join`, `joined`, `sync`, `leave`, `error`)
- Single-token & batch-tokens reconnect takeover with monotonic per-actor generation
- Constant-time token verification (`secrets.compare_digest`), 128-bit tokens (`tok_<32 hex>`)
- Voluntary `leave` token revocation and non-reusable actor slots within a Session
"""

from __future__ import annotations

import asyncio
import atexit
import inspect
import json
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import websockets
from websockets.asyncio.server import Server, ServerConnection
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from .discovery import register_instance as _register_instance
from .discovery import unregister_instance as _unregister_instance
from .host_in import GameJackInHost
from .out_pipeline import OutboundRecord
from .types import AuthResult

PROTOCOL_VERSION = "1"
MAX_JSON_DEPTH = 64
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})
_FORWARDED_TYPES = frozenset({"act", "signal", "goal.start", "goal.cancel", "sync", "thought"})
_AUTH_RATE_WINDOW_MS = 60_000
_AUTH_RATE_MAX_FAILURES = 5
_AUTH_RATE_BLOCK_MS = 60_000


def _default_monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _validate_decoded_json(obj: Any, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively verify nesting depth and reject lone UTF-16 surrogates."""
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        cur, depth = stack.pop()
        if isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("Lone UTF-16 surrogate not allowed") from exc
        elif isinstance(cur, dict):
            if depth >= max_depth:
                raise ValueError(f"JSON nesting depth exceeds maximum ({max_depth})")
            for k, v in cur.items():
                if isinstance(k, str):
                    try:
                        k.encode("utf-8")
                    except UnicodeEncodeError as exc:
                        raise ValueError("Lone UTF-16 surrogate not allowed") from exc
                stack.append((v, depth + 1))
        elif isinstance(cur, list):
            if depth >= max_depth:
                raise ValueError(f"JSON nesting depth exceeds maximum ({max_depth})")
            for item in cur:
                stack.append((item, depth + 1))


def loads_strict(raw: str | bytes, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """Parse JSON strictly: rejects NaN/Infinity, excessive nesting depth, and lone surrogates."""
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise ValueError(f"JSON nesting depth exceeds maximum ({max_depth})") from exc
    _validate_decoded_json(parsed, max_depth=max_depth)
    return parsed


def _const_eq(a: Any, b: Any) -> bool:
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass
class _ConnState:
    conn_id: str
    ws: ServerConnection
    joined: bool = False
    spectator: bool = False
    omniscient: bool = False
    authenticated: bool = False
    thought_enabled: bool = False
    dynamic_actions_enabled: bool = False
    handoff_enabled: bool = False
    enabled_extensions: set[str] = field(default_factory=set)
    actors: list[str] = field(default_factory=list)
    actor_gens: dict[str, int] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


AuthVerifier = Callable[[dict[str, Any] | None, str, dict[str, Any]], AuthResult]


class AgentBackend:
    """GameJack Protocol WebSocket server backend attached to a `GameJackInHost`."""

    def __init__(
        self,
        host: GameJackInHost,
        *,
        game_name: str,
        game_version: str = "0.1.0",
        bind_host: str = "127.0.0.1",
        port: int = 8765,
        allowed_origins: Iterable[str] = (),
        max_message_size: int = 1048576,
        max_actors_per_join: int = 8,
        allow_spectators: bool = False,
        allow_omniscient_spectators: bool = False,
        max_spectators: int = 16,
        allow_non_loopback: bool = False,
        retry_after_ms: int = 1000,
        auth_verifier: AuthVerifier | None = None,
        auth_schemes: Iterable[str] = (),
        require_auth: bool = False,
        loopback_auth_delay_ms: int = 1000,
        auth_clock_ms: Callable[[], int] = _default_monotonic_ms,
        force_non_loopback_rate_limit: bool = False,
        max_tracked_peers: int = 4096,
        max_pending_conns: int = 32,
        handshake_timeout_s: float = 10.0,
        on_message_enqueued: Callable[[], None] | None = None,
        register_instance: bool = True,
        game_id: str | None = None,
        runtime_mode: str | None = None,
        registry_dir: Path | str | None = None,
    ) -> None:
        if bind_host not in _LOOPBACK_HOSTS and not allow_non_loopback:
            raise ValueError(
                f"Refusing to bind non-loopback host {bind_host!r} without allow_non_loopback=True (Spec 3.4)"
            )
        if bind_host not in _LOOPBACK_HOSTS and allow_omniscient_spectators and auth_verifier is None:
            raise ValueError(
                "Refusing to enable omniscient spectators on non-loopback host without auth_verifier (Spec 11.7)"
            )
        if require_auth and auth_verifier is None:
            raise ValueError("require_auth=True requires an auth_verifier callback")
        _normalized_schemes = tuple(dict.fromkeys(s for s in auth_schemes if isinstance(s, str) and s))
        if _normalized_schemes and auth_verifier is None:
            raise ValueError("auth_schemes requires an auth_verifier callback")
        if not _is_strict_int(max_pending_conns) or max_pending_conns <= 0:
            raise ValueError("max_pending_conns must be a positive integer")
        if not isinstance(handshake_timeout_s, (int, float)) or isinstance(handshake_timeout_s, bool) or handshake_timeout_s <= 0:
            raise ValueError("handshake_timeout_s must be a positive number")
        if not _is_strict_int(max_message_size) or max_message_size <= 0:
            raise ValueError("max_message_size must be a positive integer")
        if not _is_strict_int(max_actors_per_join) or max_actors_per_join <= 0:
            raise ValueError("max_actors_per_join must be a positive integer")
        if not _is_strict_int(max_spectators) or max_spectators < 0:
            raise ValueError("max_spectators must be a non-negative integer")
        if not _is_strict_int(retry_after_ms) or retry_after_ms < 0:
            raise ValueError("retry_after_ms must be a non-negative integer")
        if not _is_strict_int(loopback_auth_delay_ms) or loopback_auth_delay_ms < 0:
            raise ValueError("loopback_auth_delay_ms must be a non-negative integer")
        if not _is_strict_int(max_tracked_peers) or max_tracked_peers <= 0:
            raise ValueError("max_tracked_peers must be a positive integer")

        self.host = host
        self.game_name = game_name
        self.game_version = game_version
        self.bind_host = bind_host
        self.requested_port = port
        self.bound_port: int | None = None
        self.session_id: str = f"ses_{secrets.token_hex(8)}"

        self._allowed_origins: frozenset[str] = frozenset(allowed_origins)
        self._max_message_size = max_message_size
        self._max_actors_per_join = max_actors_per_join
        self._allow_spectators = bool(allow_spectators)
        self._allow_omniscient_spectators = bool(allow_omniscient_spectators)
        self._max_spectators = max_spectators
        self._retry_after_ms = retry_after_ms
        self._auth_verifier = auth_verifier
        self._auth_schemes: tuple[str, ...] = _normalized_schemes
        self._require_auth = bool(require_auth)
        self._max_pending_conns = max_pending_conns
        self._handshake_timeout_s = float(handshake_timeout_s)
        self._loopback_auth_delay_ms = loopback_auth_delay_ms
        self._auth_clock_ms = auth_clock_ms
        self._force_non_loopback_rate_limit = bool(force_non_loopback_rate_limit)
        self._on_message_enqueued = on_message_enqueued
        self._register_instance = bool(register_instance)
        self._game_id = game_id
        self._runtime_mode = runtime_mode
        self._registry_dir = registry_dir
        self._registered_path: Path | None = None
        self._started_at_ms: int | None = None
        self._atexit_registered = False

        self._server: Server | None = None
        self._conns: dict[str, _ConnState] = {}
        self._tokens: dict[str, str] = {}  # token -> actor
        self._actor_token: dict[str, str] = {}  # actor -> token
        self._allocated_actors: set[str] = set()
        self._actor_gen: dict[str, int] = {}
        self._spectator_conns: set[str] = set()
        self._max_tracked_peers = max_tracked_peers
        self._auth_failures: OrderedDict[str, list[int]] = OrderedDict()
        self._auth_blocked_until: OrderedDict[str, int] = OrderedDict()

    # ── Lifecycle ─────────────────────────────────────────────────────────

    async def start(self) -> int:
        """Start the WebSocket listener and return the bound TCP port."""
        # Keep a small headroom above max_message_size so slightly oversized frames still
        # receive error(message_too_large) before close, while capping huge payloads at socket layer.
        socket_max_size = max(self._max_message_size + 8192, 16384)
        self._server = await websockets.asyncio.server.serve(
            self._handle_connection,
            host=self.bind_host,
            port=self.requested_port,
            process_request=self._process_request,
            ping_interval=15,
            ping_timeout=10,
            max_size=socket_max_size,
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("WebSocket server started without bound sockets")
        self.bound_port = int(sockets[0].getsockname()[1])
        self._started_at_ms = int(time.time() * 1000)
        if self._register_instance:
            self._write_discovery_record()
            if not self._atexit_registered:
                atexit.register(self._atexit_unregister)
                self._atexit_registered = True
        return self.bound_port

    def _write_discovery_record(self) -> None:
        if self.bound_port is None or not self._register_instance:
            return
        try:
            self._registered_path = _register_instance(
                session_id=self.session_id,
                game_name=self.game_name,
                game_version=self.game_version,
                bind_host=self.bind_host,
                port=self.bound_port,
                game_id=self._game_id,
                mode=self._runtime_mode,
                capabilities=self._build_capabilities(),
                requires_auth=self._require_auth,
                auth_schemes=list(self._auth_schemes) if self._auth_schemes else None,
                started_at_ms=self._started_at_ms,
                registry_dir=self._registry_dir,
            )
        except OSError:
            pass

    def _remove_discovery_record(self) -> None:
        try:
            _unregister_instance(self.session_id, registry_dir=self._registry_dir)
        except OSError:
            pass
        self._registered_path = None

    def _atexit_unregister(self) -> None:
        if self._registered_path is not None:
            self._remove_discovery_record()

    def update_discovery_meta(
        self,
        *,
        mode: str | None = None,
        game_id: str | None = None,
    ) -> None:
        """Update live discovery metadata (e.g., runtime mode switch) in place."""
        if mode is not None:
            self._runtime_mode = mode
        if game_id is not None:
            self._game_id = game_id
        if self.bound_port is not None and self._register_instance:
            self._write_discovery_record()

    async def stop(self) -> None:
        """Close all client connections and shut down the WebSocket server."""
        for conn in list(self._conns.values()):
            try:
                await conn.ws.close()
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self.bound_port = None
        self._remove_discovery_record()

    def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        _ = connection
        origins = request.headers.get_all("Origin")
        if not origins:
            return None  # Non-browser clients without Origin proceed per Spec 3.4
        if len(origins) != 1 or origins[0] not in self._allowed_origins:
            return Response(
                403,
                "Forbidden",
                Headers([("Content-Type", "text/plain; charset=utf-8")]),
                b"Origin not allowed",
            )
        return None

    # ── Outbound flushing ─────────────────────────────────────────────────

    async def send_records(self, records: Sequence[OutboundRecord]) -> int:
        """Send drained Host records preserving per-connection FIFO order with cross-peer concurrency."""
        grouped: dict[str, list[OutboundRecord]] = {}
        for rec in records:
            if rec.conn_id is None:
                continue
            if rec.conn_id not in self._conns:
                continue
            grouped.setdefault(rec.conn_id, []).append(rec)
        if not grouped:
            return 0

        async def _send_for_conn(conn_id: str, recs: list[OutboundRecord]) -> int:
            conn = self._conns.get(conn_id)
            if conn is None:
                return 0
            count = 0
            async with conn.send_lock:
                if self._conns.get(conn_id) is not conn:
                    return 0
                for rec in recs:
                    if rec.expires_at_ms is not None and self.host._clock_ms() >= rec.expires_at_ms:
                        continue
                    mtype = rec.message.get("type")
                    if mtype == "handoff":
                        target_actor = rec.message.get("actor")
                        if (
                            not conn.handoff_enabled
                            or not isinstance(target_actor, str)
                            or target_actor not in conn.actors
                            or conn.actor_gens.get(target_actor) != self._actor_gen.get(target_actor)
                        ):
                            continue
                    elif mtype == "actions_updated":
                        target_actor = rec.message.get("actor")
                        if not conn.dynamic_actions_enabled:
                            continue
                        if isinstance(target_actor, str) and (
                            target_actor not in conn.actors
                            or conn.actor_gens.get(target_actor) != self._actor_gen.get(target_actor)
                        ):
                            continue
                    try:
                        payload = json.dumps(rec.message, ensure_ascii=False, allow_nan=False)
                        await asyncio.wait_for(conn.ws.send(payload), timeout=5.0)
                        count += 1
                    except asyncio.TimeoutError:
                        self._conns.pop(conn_id, None)
                        try:
                            await asyncio.wait_for(conn.ws.close(code=1011, reason="send timeout"), timeout=1.0)
                        except Exception:
                            transport = getattr(conn.ws, "transport", None)
                            if transport is not None:
                                try:
                                    transport.abort()
                                except Exception:
                                    pass
                        break
                    except (ConnectionClosed, OSError):
                        break
                    except (TypeError, ValueError, UnicodeEncodeError):
                        continue
            return count

        if len(grouped) == 1:
            cid, recs = next(iter(grouped.items()))
            return await _send_for_conn(cid, recs)
        results = await asyncio.gather(
            *(_send_for_conn(cid, recs) for cid, recs in grouped.items()),
            return_exceptions=True,
        )
        return sum(r for r in results if isinstance(r, int))

    async def flush_outbound(self, *, force_warns: bool = False) -> int:
        """Drain ordered messages from Host and send each to its WebSocket connection."""
        return await self.send_records(self.host.drain_outbound(force_warns=force_warns))

    async def _send_json(self, ws: ServerConnection, msg: dict[str, Any]) -> None:
        try:
            payload = json.dumps(msg, ensure_ascii=False, allow_nan=False)
            await asyncio.wait_for(ws.send(payload), timeout=5.0)
        except (ConnectionClosed, asyncio.TimeoutError, OSError, TypeError, ValueError, UnicodeEncodeError):
            pass

    async def _send_error_and_close(
        self,
        ws: ServerConnection,
        code: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        msg: dict[str, Any] = {"type": "error", "code": code}
        if extra:
            msg.update(extra)
        await self._send_json(ws, msg)
        try:
            await ws.close()
        except Exception:
            pass

    # ── Connection handler ────────────────────────────────────────────────

    async def _handle_connection(self, ws: ServerConnection) -> None:
        pending_count = sum(1 for c in self._conns.values() if not c.joined)
        if pending_count >= self._max_pending_conns:
            await self._send_error_and_close(ws, "room_full", {"retry_after_ms": self._retry_after_ms})
            return

        conn_id = f"conn_{secrets.token_hex(8)}"
        conn = _ConnState(conn_id=conn_id, ws=ws)
        self._conns[conn_id] = conn
        try:
            # First frame MUST be `join` within handshake_timeout_s
            try:
                first_raw = await asyncio.wait_for(ws.recv(), timeout=self._handshake_timeout_s)
            except asyncio.TimeoutError:
                await self._send_error_and_close(ws, "malformed", {"message": "handshake timeout"})
                return

            if isinstance(first_raw, bytes):
                await self._send_error_and_close(ws, "malformed")
                return
            if len(first_raw.encode("utf-8")) > self._max_message_size:
                await self._send_error_and_close(ws, "message_too_large")
                return
            try:
                first_msg = loads_strict(first_raw)
            except (ValueError, TypeError):
                await self._send_error_and_close(ws, "malformed")
                return
            if not isinstance(first_msg, dict):
                await self._send_error_and_close(ws, "malformed")
                return
            if not await self._handle_join(conn, first_msg):
                return

            async for raw in ws:
                if isinstance(raw, bytes):
                    await self._send_json(ws, {"type": "error", "code": "malformed"})
                    continue

                if len(raw.encode("utf-8")) > self._max_message_size:
                    await self._send_error_and_close(ws, "message_too_large")
                    return

                try:
                    msg = loads_strict(raw)
                except (ValueError, TypeError):
                    await self._send_json(ws, {"type": "error", "code": "malformed"})
                    continue

                if not isinstance(msg, dict):
                    await self._send_json(ws, {"type": "error", "code": "malformed"})
                    continue

                keep_open = await self._handle_joined_msg(conn, msg)
                if not keep_open:
                    return
        except ConnectionClosed:
            pass
        finally:
            self._on_conn_closed(conn)

    def _lookup_token_actor(self, candidate: str) -> str | None:
        matched: str | None = None
        for known_token, actor in self._tokens.items():
            if _const_eq(known_token, candidate):
                matched = actor
        if matched is None:
            return None
        if self.host.is_actor_retired(matched):
            return None
        return matched

    def _detach_actor_from_other_conns(self, actor: str, keep_conn_id: str) -> None:
        for other_id, other_conn in self._conns.items():
            if other_id == keep_conn_id:
                continue
            if actor in other_conn.actors:
                other_conn.actors.remove(actor)
                other_conn.actor_gens.pop(actor, None)

    def _peer_key(self, ws: ServerConnection) -> tuple[str, bool]:
        remote = ws.remote_address
        host = str(remote[0]) if isinstance(remote, tuple) and remote else "unknown"
        is_loopback = (host in _LOOPBACK_HOSTS) and (not self._force_non_loopback_rate_limit)
        return host, is_loopback

    def _prune_auth_tracking(self, now: int) -> None:
        cutoff = now - _AUTH_RATE_WINDOW_MS
        for peer, ts_list in list(self._auth_failures.items()):
            fresh = [ts for ts in ts_list if ts >= cutoff]
            if fresh:
                self._auth_failures[peer] = fresh
            else:
                self._auth_failures.pop(peer, None)
        for peer, until in list(self._auth_blocked_until.items()):
            if now >= until:
                self._auth_blocked_until.pop(peer, None)

    def _check_auth_rate_block(self, peer_host: str, is_loopback: bool) -> int | None:
        if is_loopback:
            return None
        now = self._auth_clock_ms()
        blocked_until = self._auth_blocked_until.get(peer_host)
        if blocked_until is not None and now < blocked_until:
            return max(1, blocked_until - now)
        if blocked_until is not None and now >= blocked_until:
            self._auth_blocked_until.pop(peer_host, None)
        return None

    async def _apply_auth_failure_penalty(
        self,
        peer_host: str,
        is_loopback: bool,
        *,
        exempt_rate_limit: bool = False,
    ) -> int | None:
        """Apply Spec 10.2 auth failure delay (loopback) or rate limit (non-loopback)."""
        if is_loopback:
            if self._loopback_auth_delay_ms > 0:
                await asyncio.sleep(self._loopback_auth_delay_ms / 1000.0)
            return None
        if exempt_rate_limit:
            return None
        now = self._auth_clock_ms()
        if len(self._auth_failures) >= self._max_tracked_peers or len(self._auth_blocked_until) >= self._max_tracked_peers:
            self._prune_auth_tracking(now)
        cutoff = now - _AUTH_RATE_WINDOW_MS
        recent = [ts for ts in self._auth_failures.get(peer_host, ()) if ts >= cutoff]
        recent.append(now)
        if peer_host not in self._auth_failures and len(self._auth_failures) >= self._max_tracked_peers:
            self._auth_failures.popitem(last=False)
        self._auth_failures[peer_host] = recent
        self._auth_failures.move_to_end(peer_host)
        if len(recent) >= _AUTH_RATE_MAX_FAILURES:
            if peer_host not in self._auth_blocked_until and len(self._auth_blocked_until) >= self._max_tracked_peers:
                self._auth_blocked_until.popitem(last=False)
            self._auth_blocked_until[peer_host] = now + _AUTH_RATE_BLOCK_MS
            self._auth_blocked_until.move_to_end(peer_host)
            self._auth_failures.pop(peer_host, None)
            return _AUTH_RATE_BLOCK_MS
        return None

    def _build_capabilities(
        self,
        *,
        omniscient_granted: bool | None = None,
        requested_extensions: Iterable[str] | None = None,
    ) -> dict[str, bool]:
        req = set(requested_extensions) if requested_extensions is not None else None
        return {
            "copilot": False,
            "spectator": self._allow_spectators or bool(omniscient_granted),
            "spectator_omniscient": (
                self._allow_omniscient_spectators
                if omniscient_granted is None
                else bool(omniscient_granted)
            ),
            "auth": self._auth_verifier is not None or self._require_auth,
            "thought": self.host.allow_thoughts and (True if req is None else "thought" in req),
            "dynamic_actions": self.host.allow_dynamic_actions and (True if req is None else "dynamic_actions" in req),
            "handoff": self.host.allow_handoff and (True if req is None else "handoff" in req),
        }

    def _build_limits(self, *, thought_enabled: bool | None = None) -> dict[str, int]:
        limits: dict[str, int] = {
            "max_message_size": self._max_message_size,
            "max_actors_per_join": self._max_actors_per_join,
        }
        if self._allow_spectators or self._allow_omniscient_spectators:
            limits["max_spectators"] = self._max_spectators
        if self.host.allow_thoughts if thought_enabled is None else thought_enabled:
            limits["max_thought_length"] = self.host.max_thought_length
        return limits

    async def _handle_join(self, conn: _ConnState, msg: dict[str, Any]) -> bool:
        ws = conn.ws
        peer_host, is_loopback = self._peer_key(ws)
        retry_blocked_ms = self._check_auth_rate_block(peer_host, is_loopback)
        if retry_blocked_ms is not None:
            await self._send_error_and_close(ws, "auth_failed", {"retry_after_ms": retry_blocked_ms})
            return False

        if msg.get("type") != "join":
            await self._send_error_and_close(ws, "malformed")
            return False

        if msg.get("v") != PROTOCOL_VERSION:
            await self._send_error_and_close(ws, "version_mismatch")
            return False

        if "client_info" in msg:
            ci = msg["client_info"]
            if (
                not isinstance(ci, dict)
                or not isinstance(ci.get("name"), str)
                or not isinstance(ci.get("version"), str)
            ):
                await self._send_error_and_close(ws, "malformed")
                return False

        ext_list: list[str] = []
        if "extensions" in msg:
            ext = msg["extensions"]
            if not isinstance(ext, list) or not all(isinstance(item, str) and item for item in ext):
                await self._send_error_and_close(ws, "malformed")
                return False
            ext_list = list(ext)

        auth_payload: dict[str, Any] | None = None
        if "auth" in msg:
            raw_auth = msg["auth"]
            if (
                not isinstance(raw_auth, dict)
                or not isinstance(raw_auth.get("scheme"), str)
                or not raw_auth["scheme"]
                or not isinstance(raw_auth.get("credential"), str)
                or not raw_auth["credential"]
            ):
                await self._send_error_and_close(ws, "malformed")
                return False
            auth_payload = raw_auth

        has_token = "token" in msg
        has_tokens = "tokens" in msg
        has_count = "count" in msg
        if (int(has_token) + int(has_tokens) + int(has_count)) > 1:
            await self._send_error_and_close(ws, "malformed")
            return False

        role = msg.get("role", "actor")
        if role not in ("actor", "spectator"):
            await self._send_error_and_close(ws, "malformed")
            return False

        if role == "spectator" and (has_token or has_tokens or has_count):
            await self._send_error_and_close(ws, "malformed")
            return False

        # Auth extension verification (Spec 11.6) — fail-closed when auth payload supplied without verifier
        auth_verdict: AuthResult | None = None
        if self._require_auth and auth_payload is None:
            extra_req: dict[str, Any] | None = {"schemes": list(self._auth_schemes)} if self._auth_schemes else None
            await self._send_error_and_close(ws, "auth_required", extra_req)
            return False

        if auth_payload is not None and self._auth_verifier is None:
            retry_ms = await self._apply_auth_failure_penalty(peer_host, is_loopback)
            extra_fail = {"retry_after_ms": retry_ms} if retry_ms is not None else None
            await self._send_error_and_close(ws, "auth_failed", extra_fail)
            return False

        if auth_payload is not None and self._auth_schemes and auth_payload["scheme"] not in self._auth_schemes:
            await self._send_error_and_close(ws, "auth_required", {"schemes": list(self._auth_schemes)})
            return False

        if self._auth_verifier is not None and (self._require_auth or auth_payload is not None):
            try:
                is_async_callable = inspect.iscoroutinefunction(self._auth_verifier) or inspect.iscoroutinefunction(
                    getattr(self._auth_verifier, "__call__", None)
                )
                if is_async_callable:
                    auth_verdict = await asyncio.wait_for(
                        self._auth_verifier(auth_payload, role, msg), timeout=5.0
                    )
                else:
                    raw_res = await asyncio.wait_for(
                        asyncio.to_thread(self._auth_verifier, auth_payload, role, msg), timeout=5.0
                    )
                    if inspect.isawaitable(raw_res):
                        auth_verdict = await asyncio.wait_for(raw_res, timeout=5.0)
                    else:
                        auth_verdict = raw_res
                if not isinstance(auth_verdict, AuthResult):
                    raise TypeError("auth_verifier must return AuthResult")
                if not isinstance(auth_verdict.ok, bool):
                    raise TypeError("AuthResult.ok must be a bool")
                if not isinstance(auth_verdict.allow_omniscient, bool):
                    raise TypeError("AuthResult.allow_omniscient must be a bool")
                if not isinstance(auth_verdict.allowed_roles, (tuple, list, set, frozenset)) or not all(
                    isinstance(r, str) for r in auth_verdict.allowed_roles
                ):
                    raise TypeError("AuthResult.allowed_roles must be a collection of strings")
                if auth_verdict.actors is not None and (
                    not isinstance(auth_verdict.actors, (tuple, list, set, frozenset))
                    or not all(isinstance(a, str) and a for a in auth_verdict.actors)
                ):
                    raise TypeError("AuthResult.actors must be None or a collection of non-empty strings")
                if auth_verdict.schemes is not None and (
                    not isinstance(auth_verdict.schemes, (tuple, list, set, frozenset))
                    or not all(isinstance(s, str) and s for s in auth_verdict.schemes)
                ):
                    raise TypeError("AuthResult.schemes must be None or a collection of non-empty strings")
                if auth_verdict.code is not None and not isinstance(auth_verdict.code, str):
                    raise TypeError("AuthResult.code must be None or a string")
            except Exception:
                retry_ms = await self._apply_auth_failure_penalty(peer_host, is_loopback)
                extra_fail = {"retry_after_ms": retry_ms} if retry_ms is not None else None
                await self._send_error_and_close(ws, "auth_failed", extra_fail)
                return False
            if not auth_verdict.ok:
                if auth_verdict.code == "auth_required":
                    schemes = list(auth_verdict.schemes) if auth_verdict.schemes else list(self._auth_schemes)
                    extra_verdict = {"schemes": schemes} if schemes else None
                    await self._send_error_and_close(ws, "auth_required", extra_verdict)
                    return False
                retry_ms = await self._apply_auth_failure_penalty(peer_host, is_loopback)
                extra_fail = {"retry_after_ms": retry_ms} if retry_ms is not None else None
                await self._send_error_and_close(ws, "auth_failed", extra_fail)
                return False
            if role not in auth_verdict.allowed_roles:
                retry_ms = await self._apply_auth_failure_penalty(peer_host, is_loopback)
                extra_fail = {"retry_after_ms": retry_ms} if retry_ms is not None else None
                await self._send_error_and_close(ws, "auth_failed", extra_fail)
                return False
            conn.authenticated = True

        if role == "spectator":
            if "spectator" not in ext_list:
                await self._send_error_and_close(ws, "malformed")
                return False
            wants_omniscient = "spectator_omniscient" in ext_list
            if wants_omniscient:
                if not self._allow_omniscient_spectators:
                    grant_omniscient = False
                elif self._auth_verifier is not None:
                    grant_omniscient = bool(auth_verdict is not None and auth_verdict.allow_omniscient)
                else:
                    grant_omniscient = True
            else:
                grant_omniscient = False

            if not self._allow_spectators and not grant_omniscient:
                await self._send_error_and_close(ws, "room_full", {"retry_after_ms": self._retry_after_ms})
                return False
            if len(self._spectator_conns) >= self._max_spectators:
                await self._send_error_and_close(ws, "room_full", {"retry_after_ms": self._retry_after_ms})
                return False

            conn.joined = True
            conn.spectator = True
            conn.omniscient = grant_omniscient
            conn.enabled_extensions = set(ext_list)
            self._spectator_conns.add(conn.conn_id)
            if grant_omniscient:
                init_frame = self.host.attach_omniscient_spectator(conn.conn_id)
            else:
                init_frame = self.host.attach_spectator(conn.conn_id)

            joined_spec: dict[str, Any] = {
                "type": "joined",
                "v": PROTOCOL_VERSION,
                "role": "spectator",
                "spectator_view": self.host.spectator_view(omniscient=grant_omniscient).to_wire(),
                "session_id": self.session_id,
                "game": {"name": self.game_name, "version": self.game_version},
                "actors": [],
                "action_defs": self.host.action_defs_wire,
                "capabilities": self._build_capabilities(
                    omniscient_granted=grant_omniscient,
                    requested_extensions=ext_list,
                ),
                "limits": self._build_limits(thought_enabled=False),
            }
            await self._send_json(ws, joined_spec)
            await self._send_json(ws, init_frame)
            return True

        reconnected = False
        actors: list[str] = []
        allowed_actor_set: set[str] | None = (
            set(auth_verdict.actors) if (auth_verdict is not None and auth_verdict.actors is not None) else None
        )

        if has_token:
            raw_tok = msg["token"]
            if not isinstance(raw_tok, str) or not raw_tok:
                await self._send_error_and_close(ws, "malformed")
                return False
            actor = self._lookup_token_actor(raw_tok)
            if actor is None or (allowed_actor_set is not None and actor not in allowed_actor_set):
                # Spec 9.4 & 10.2: actor_unauthorized carries NO recovery fields for single token
                await self._apply_auth_failure_penalty(
                    peer_host,
                    is_loopback,
                    exempt_rate_limit=conn.authenticated,
                )
                await self._send_error_and_close(ws, "actor_unauthorized")
                return False
            actors = [actor]
            reconnected = True

        elif has_tokens:
            raw_tokens = msg["tokens"]
            if (
                not isinstance(raw_tokens, list)
                or len(raw_tokens) == 0
                or not all(isinstance(t, str) and t for t in raw_tokens)
            ):
                await self._send_error_and_close(ws, "malformed")
                return False
            if len(set(raw_tokens)) != len(raw_tokens):
                await self._send_error_and_close(ws, "malformed")
                return False
            for idx, tok in enumerate(raw_tokens):
                actor = self._lookup_token_actor(tok)
                if actor is None or (allowed_actor_set is not None and actor not in allowed_actor_set):
                    # Spec 5.1 & 9.4 & 11.6: token_index is sole exception; valid auth exempts restart ban
                    await self._apply_auth_failure_penalty(
                        peer_host,
                        is_loopback,
                        exempt_rate_limit=conn.authenticated,
                    )
                    await self._send_error_and_close(ws, "actor_unauthorized", {"token_index": idx})
                    return False
                actors.append(actor)
            reconnected = True

        else:
            count = msg.get("count", 1)
            if not _is_strict_int(count) or count < 1:
                await self._send_error_and_close(ws, "malformed")
                return False
            if count > self._max_actors_per_join:
                await self._send_error_and_close(ws, "room_full", {"retry_after_ms": self._retry_after_ms})
                return False
            available = [
                a
                for a in self.host.list_declared_agent_actors()
                if a not in self._allocated_actors and (allowed_actor_set is None or a in allowed_actor_set)
            ]
            if len(available) < count:
                await self._send_error_and_close(ws, "room_full", {"retry_after_ms": self._retry_after_ms})
                return False
            actors = available[:count]
            for actor in actors:
                tok = f"tok_{secrets.token_hex(16)}"
                self._tokens[tok] = actor
                self._actor_token[actor] = tok
                self._allocated_actors.add(actor)

        # Bind actors with strictly monotonic internal generation
        for actor in actors:
            if reconnected:
                self._detach_actor_from_other_conns(actor, conn.conn_id)
            gen = self._actor_gen.get(actor, 0) + 1
            self._actor_gen[actor] = gen
            conn.actors.append(actor)
            conn.actor_gens[actor] = gen

        conn.joined = True
        conn.enabled_extensions = set(ext_list)
        conn.thought_enabled = self.host.allow_thoughts and ("thought" in conn.enabled_extensions)
        conn.dynamic_actions_enabled = self.host.allow_dynamic_actions and (
            "dynamic_actions" in conn.enabled_extensions
        )
        conn.handoff_enabled = self.host.allow_handoff and ("handoff" in conn.enabled_extensions)
        self.host.attach_connection(conn.conn_id, actors, reconnected=reconnected)

        joined_actors = [
            {**self.host.get_actor_snapshot(a), "token": self._actor_token[a]} for a in actors
        ]
        joined_msg: dict[str, Any] = {
            "type": "joined",
            "v": PROTOCOL_VERSION,
            "session_id": self.session_id,
            "game": {"name": self.game_name, "version": self.game_version},
            "actors": joined_actors,
            "action_defs": self.host.action_defs_wire,
            "capabilities": self._build_capabilities(requested_extensions=ext_list),
            "limits": self._build_limits(thought_enabled=conn.thought_enabled),
        }
        await self._send_json(ws, joined_msg)
        if self._on_message_enqueued is not None:
            self._on_message_enqueued()
        return True

    async def _handle_joined_msg(self, conn: _ConnState, msg: dict[str, Any]) -> bool:
        mtype = msg.get("type")
        if mtype == "join":
            # Spec 4.1: duplicate join after joined -> runtime malformed, do NOT close
            await self._send_json(conn.ws, {"type": "error", "code": "malformed"})
            return True

        if conn.spectator:
            if mtype == "sync":
                frame = self.host.get_omniscient_frame() if conn.omniscient else self.host.get_spectator_frame()
                await self._send_json(conn.ws, frame)
                return True
            if mtype == "leave":
                self._spectator_conns.discard(conn.conn_id)
                if conn.omniscient:
                    self.host.detach_omniscient_spectator(conn.conn_id)
                else:
                    self.host.detach_spectator(conn.conn_id)
                try:
                    await conn.ws.close()
                except Exception:
                    pass
                return False
            if mtype in ("act", "signal", "goal.start", "goal.cancel", "thought"):
                await self._send_json(conn.ws, {"type": "error", "code": "actor_unauthorized"})
                return True
            await self._send_json(conn.ws, {"type": "error", "code": "malformed"})
            return True

        if mtype == "leave":
            raw_actor = msg.get("actor")
            if raw_actor is not None:
                if not isinstance(raw_actor, str) or not raw_actor:
                    await self._send_json(conn.ws, {"type": "error", "code": "malformed"})
                    return True
                if raw_actor not in conn.actors:
                    await self._send_json(conn.ws, {"type": "error", "code": "actor_unauthorized"})
                    return True
                targets = [raw_actor]
            else:
                targets = list(conn.actors)

            for actor in targets:
                tok = self._actor_token.pop(actor, None)
                if tok is not None:
                    self._tokens.pop(tok, None)
                if actor in conn.actors:
                    conn.actors.remove(actor)
                conn.actor_gens.pop(actor, None)
                self.host.leave_actor(conn.conn_id, actor)

            if self._on_message_enqueued is not None:
                self._on_message_enqueued()

            if not conn.actors:
                try:
                    await conn.ws.close()
                except Exception:
                    pass
                return False
            return True

        if mtype in _FORWARDED_TYPES:
            # K5: Immediately verify active ownership generation before forwarding so a superseded
            # connection can never inject commands during the window before host.tick() drains attach_conn.
            raw_actor = msg.get("actor")
            unauthorized_actor: str | None = None
            is_authorized = False
            if raw_actor is not None:
                if not isinstance(raw_actor, str) or not raw_actor:
                    await self._send_json(conn.ws, {"type": "error", "code": "malformed"})
                    return True
                if (
                    raw_actor in conn.actors
                    and conn.actor_gens.get(raw_actor) == self._actor_gen.get(raw_actor)
                ):
                    is_authorized = True
                else:
                    unauthorized_actor = raw_actor
            elif len(conn.actors) == 1:
                only = conn.actors[0]
                if conn.actor_gens.get(only) == self._actor_gen.get(only):
                    is_authorized = True
                else:
                    unauthorized_actor = only
            elif mtype == "sync" and len(conn.actors) > 1:
                is_authorized = any(
                    conn.actor_gens.get(a) == self._actor_gen.get(a) for a in conn.actors
                )
            elif len(conn.actors) == 0:
                is_authorized = False
            else:
                await self._send_json(conn.ws, {"type": "error", "code": "malformed"})
                return True

            if not is_authorized:
                req_id = msg.get("id")
                if (
                    mtype in ("act", "goal.start", "goal.cancel")
                    and unauthorized_actor is not None
                    and isinstance(req_id, str)
                    and req_id
                ):
                    await self._send_json(
                        conn.ws,
                        {
                            "type": "ack",
                            "actor": unauthorized_actor,
                            "id": req_id,
                            "ok": False,
                            "code": "actor_unauthorized",
                        },
                    )
                elif mtype == "signal" and unauthorized_actor is not None and isinstance(msg.get("action"), str) and msg["action"]:
                    self.host.record_external_warn(
                        conn.conn_id,
                        unauthorized_actor,
                        msg["action"],
                        "actor_unauthorized",
                    )
                    if self._on_message_enqueued is not None:
                        self._on_message_enqueued()
                elif mtype == "thought" and unauthorized_actor is not None:
                    self.host.record_external_warn(
                        conn.conn_id,
                        unauthorized_actor,
                        "$thought",
                        "actor_unauthorized",
                    )
                    if self._on_message_enqueued is not None:
                        self._on_message_enqueued()
                else:
                    await self._send_json(conn.ws, {"type": "error", "code": "actor_unauthorized"})
                return True

            if mtype == "thought" and not conn.thought_enabled:
                target_actor = (
                    raw_actor
                    if isinstance(raw_actor, str) and raw_actor
                    else (conn.actors[0] if len(conn.actors) == 1 else "$thought")
                )
                self.host.record_external_warn(
                    conn.conn_id,
                    target_actor,
                    "$thought",
                    "extension_disabled",
                    {"message": "thought extension was not negotiated for this session"},
                )
                if self._on_message_enqueued is not None:
                    self._on_message_enqueued()
                return True

            accepted = self.host.submit_network_message(conn.conn_id, msg)
            if not accepted:
                target_actor = (
                    raw_actor
                    if isinstance(raw_actor, str) and raw_actor
                    else (conn.actors[0] if len(conn.actors) == 1 else None)
                )
                req_id = msg.get("id")
                if (
                    mtype in ("act", "goal.start", "goal.cancel")
                    and target_actor is not None
                    and isinstance(req_id, str)
                    and req_id
                ):
                    await self._send_json(
                        conn.ws,
                        {
                            "type": "ack",
                            "actor": target_actor,
                            "id": req_id,
                            "ok": False,
                            "code": "action_failed",
                            "message": "host inbox full",
                        },
                    )
                elif mtype == "signal" and target_actor is not None and isinstance(msg.get("action"), str) and msg["action"]:
                    self.host.record_external_warn(
                        conn.conn_id, target_actor, msg["action"], "rate_limited", {"message": "host inbox full"}
                    )
                elif mtype == "thought" and target_actor is not None:
                    self.host.record_external_warn(
                        conn.conn_id, target_actor, "$thought", "rate_limited", {"message": "host inbox full"}
                    )
                else:
                    await self._send_json(
                        conn.ws,
                        {
                            "type": "error",
                            "code": "rate_limited",
                            "retry_after_ms": self._retry_after_ms,
                            "message": "host inbox full",
                        },
                    )
                return True
            if self._on_message_enqueued is not None:
                self._on_message_enqueued()
            return True

        await self._send_json(conn.ws, {"type": "error", "code": "malformed"})
        return True

    def _on_conn_closed(self, conn: _ConnState) -> None:
        self._conns.pop(conn.conn_id, None)
        if not conn.joined:
            return
        if conn.spectator:
            self._spectator_conns.discard(conn.conn_id)
            if conn.omniscient:
                self.host.detach_omniscient_spectator(conn.conn_id)
            else:
                self.host.detach_spectator(conn.conn_id)
            return
        notified = False
        for actor in list(conn.actors):
            gen = conn.actor_gens.get(actor)
            if gen is not None and gen == self._actor_gen.get(actor):
                self.host.detach_actor(conn.conn_id, actor, reason="disconnected")
                notified = True
        conn.actors.clear()
        conn.actor_gens.clear()
        if notified and self._on_message_enqueued is not None:
            self._on_message_enqueued()


class ThreadedAgentBackend:
    """Thread-safe wrapper running `AgentBackend` on a dedicated daemon asyncio thread.

    Lets a synchronous game loop (e.g. 60 FPS pygame window) expose a live WebSocket
    port without blocking rendering or risking out-of-order concurrent sends.
    """

    def __init__(self, backend: AgentBackend, *, max_queued_batches: int = 256) -> None:
        if not _is_strict_int(max_queued_batches) or max_queued_batches <= 0:
            raise ValueError("max_queued_batches must be a positive integer")
        self.backend = backend
        self._max_queued_batches = max_queued_batches
        self._pending_batches = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._queue: asyncio.Queue[list[OutboundRecord] | None] | None = None
        self._sender_task: asyncio.Task[None] | None = None
        self._start_error: BaseException | None = None
        self._started = threading.Event()
        self._stopped = threading.Event()
        self._flush_lock = threading.Lock()
        self._closing = False

    @property
    def bound_port(self) -> int | None:
        return self.backend.bound_port

    @property
    def session_id(self) -> str:
        return self.backend.session_id

    def update_discovery_meta(
        self,
        *,
        mode: str | None = None,
        game_id: str | None = None,
    ) -> None:
        """Forward live discovery metadata updates to the underlying `AgentBackend`."""
        self.backend.update_discovery_meta(mode=mode, game_id=game_id)

    def start(self, timeout: float = 5.0) -> int:
        """Start the background asyncio server thread and return the bound TCP port."""
        if self._thread is not None and self._thread.is_alive():
            if self.backend.bound_port is None:
                raise RuntimeError("ThreadedAgentBackend running without bound port")
            return self.backend.bound_port

        self._started.clear()
        self._stopped.clear()
        self._start_error = None
        with self._flush_lock:
            self._closing = False
            self._pending_batches = 0

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                queue: asyncio.Queue[list[OutboundRecord] | None] = asyncio.Queue()
                self._queue = queue

                async def _sender_loop() -> None:
                    while True:
                        batch = await queue.get()
                        if batch is None:
                            return
                        try:
                            await self.backend.send_records(batch)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass
                        finally:
                            with self._flush_lock:
                                self._pending_batches = max(0, self._pending_batches - 1)

                loop.run_until_complete(self.backend.start())
                self._sender_task = loop.create_task(_sender_loop())
            except BaseException as exc:
                self._start_error = exc
                self._started.set()
                loop.close()
                self._loop = None
                self._stopped.set()
                return

            self._started.set()
            try:
                loop.run_forever()
            finally:
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                finally:
                    loop.close()
                    self._loop = None
                    self._queue = None
                    self._sender_task = None
                    self._stopped.set()

        self._thread = threading.Thread(target=_runner, name="gamejack-agent-backend", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout=timeout):
            raise TimeoutError("Timed out starting ThreadedAgentBackend")
        if self._start_error is not None:
            raise self._start_error
        assert self.backend.bound_port is not None
        return self.backend.bound_port

    def flush_outbound(self, *, force_warns: bool = False) -> int:
        """Synchronously drain ordered Host records and enqueue them onto the sender loop.

        Checks backpressure before draining so records remain in `OutPipeline` (frames coalesce,
        control messages stay intact) and returns `0` when the sender queue is full.
        """
        with self._flush_lock:
            if self._closing:
                return 0
            loop = self._loop
            queue = self._queue
            if loop is None or queue is None or loop.is_closed():
                return 0
            if self._pending_batches >= self._max_queued_batches:
                return 0
            records = self.backend.host.drain_outbound(force_warns=force_warns)
            if not records:
                return 0
            self._pending_batches += 1
            try:
                loop.call_soon_threadsafe(queue.put_nowait, records)
            except RuntimeError:
                self._pending_batches = max(0, self._pending_batches - 1)
                return 0
            return len(records)

    def stop(self, timeout: float = 5.0) -> None:
        """Drain queued outbound messages, close server, and join the background thread."""
        with self._flush_lock:
            self._closing = True
            loop = self._loop
            queue = self._queue
            thread = self._thread
        if loop is None or thread is None:
            return

        async def _shutdown() -> None:
            if queue is not None:
                queue.put_nowait(None)
            if self._sender_task is not None:
                try:
                    await self._sender_task
                except asyncio.CancelledError:
                    pass
            await self.backend.stop()

        try:
            if not loop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
                fut.result(timeout=timeout)
                loop.call_soon_threadsafe(loop.stop)
        except Exception:
            if not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=timeout)
        self._thread = None
