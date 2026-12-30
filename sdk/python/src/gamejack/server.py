"""Pure GameJack (GJ) v1.0 WebSocket control-plane + same-port HTTP data-plane server."""

from __future__ import annotations

import asyncio
import http
import json
import secrets
import urllib.parse
from collections import OrderedDict
from collections.abc import Generator
from typing import Any

import websockets
from websockets.asyncio.server import Server, ServerConnection
from websockets.datastructures import Headers
from websockets.exceptions import InvalidMessage
from websockets.http11 import HeaderLineTooLong, Request, RequestLineTooLong, Response, TooManyHeaders, parse_headers, parse_line
from websockets.protocol import CONNECTING, Protocol

from gamejack.adapter import GameAdapter
from gamejack.protocol import (
    ALLOWED_ERROR_RECOVERY,
    ALLOWED_ROLES,
    ALLOWED_VIEWS,
    PROTOCOL_MAJOR,
    PROTOCOL_VERSION,
    parse_major,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def _http_resp(status: int, reason: str, body: bytes, content_type: str = "text/plain; charset=utf-8") -> Response:
    return Response(
        status,
        reason,
        Headers([("Content-Type", content_type)]),
        body,
    )


def _is_loopback_host(host_header: str) -> bool:
    raw = host_header.strip().lower()
    if not raw:
        return False
    if raw.startswith("["):
        end = raw.find("]")
        hostname = raw[: end + 1] if end != -1 else raw
    else:
        hostname = raw.split(":", 1)[0]
    return hostname in _LOOPBACK_HOSTS


def _make_http_connection_cls(max_post_bytes: int) -> type[ServerConnection]:
    """Create a `ServerConnection` subclass that reads bounded HTTP POST bodies on the same port."""

    class _GameJackServerConnection(ServerConnection):
        def __init__(self, protocol: Any, server: Server, **kwargs: Any) -> None:
            self._http_body: bytes = b""
            self._http_body_too_large: bool = False
            super().__init__(protocol, server, **kwargs)
            self.protocol.parser = self._parse_with_post_body()
            next(self.protocol.parser)

        def _parse_with_post_body(self) -> Generator[None]:
            proto = self.protocol
            if proto.state is CONNECTING:
                try:
                    request_line = yield from parse_line(proto.reader.read_line, RequestLineTooLong)
                    raw_method, raw_path, raw_protocol = request_line.split(b" ", 2)
                    if raw_protocol not in (b"HTTP/1.1", b"HTTP/1.0"):
                        raise ValueError("unsupported HTTP protocol")
                    method = raw_method.decode("ascii")
                    path = raw_path.decode("ascii")
                    protocol_str = raw_protocol.decode("ascii")
                    headers = yield from parse_headers(proto.reader.read_line)
                    if "Transfer-Encoding" in headers:
                        raise NotImplementedError("transfer codings aren't supported")
                    cl_values = headers.get_all("Content-Length")
                    if cl_values:
                        unique_cl = set(cl_values)
                        if len(unique_cl) != 1:
                            raise ValueError("conflicting Content-Length headers")
                        content_length = int(next(iter(unique_cl)))
                        if content_length < 0:
                            raise ValueError("negative Content-Length")
                        if content_length > 0:
                            if method != "POST":
                                raise ValueError("unsupported request body")
                            if content_length > max_post_bytes:
                                self._http_body_too_large = True
                            else:
                                self._http_body = bytes((yield from proto.reader.read_exact(content_length)))
                    request = Request(path, headers, method, protocol_str)
                except RequestLineTooLong as exc:
                    proto.handshake_exc = exc
                    proto.send_response(proto.reject(http.HTTPStatus.REQUEST_URI_TOO_LONG, f"{exc}\n"))
                    yield
                    return
                except (HeaderLineTooLong, TooManyHeaders) as exc:
                    proto.handshake_exc = exc
                    proto.send_response(proto.reject(http.HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, f"{exc}\n"))
                    yield
                    return
                except Exception as exc:
                    proto.handshake_exc = InvalidMessage("did not receive a valid HTTP request")
                    proto.handshake_exc.__cause__ = exc
                    proto.send_eof()
                    proto.parser = proto.discard()
                    next(proto.parser)
                    yield
                    return

                proto.events.append(request)

            yield from Protocol.parse(proto)

    return _GameJackServerConnection


class GameJackServer:
    """Single-port GameJack v1.0 server (WS control plane + optional HTTP data plane)."""

    def __init__(
        self,
        game_cls: type[GameAdapter],
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        error_recovery: str | None = "legal_list",
        allow_spectators: bool = True,
        allow_omniscient: bool = False,
        spectator_token: str | None = None,
        allow_reset: bool | None = None,
        enable_http_data: bool | None = None,
        allow_replay: bool = False,
        allow_debug: bool | None = None,
        debug_token: str | None = None,
        max_asset_bytes: int = 2 * 1024 * 1024,
        max_debug_body_bytes: int = 64 * 1024,
        max_ack_cache: int = 512,
    ) -> None:
        self._game_cls = game_cls
        self.game: GameAdapter = game_cls()
        self.host = host
        self.port = port
        self.protocol_version = PROTOCOL_VERSION
        self.error_recovery = error_recovery if error_recovery in ALLOWED_ERROR_RECOVERY else None
        self.allow_spectators = allow_spectators
        self.allow_omniscient = allow_omniscient
        self.spectator_token = spectator_token
        self.allow_reset = bool(game_cls.allow_reset) if allow_reset is None else allow_reset
        self.enable_http_data = bool(game_cls.http_data) if enable_http_data is None else enable_http_data
        self.allow_replay = allow_replay
        self.allow_debug = bool(game_cls.allow_debug) if allow_debug is None else allow_debug
        self.debug_token = debug_token
        self.max_asset_bytes = max_asset_bytes
        self.max_debug_body_bytes = max_debug_body_bytes
        self.max_ack_cache = max_ack_cache

        self._lock = asyncio.Lock()
        self._ws_server: Server | None = None
        self._connections: dict[str, ServerConnection] = {}
        self._token_to_seat: dict[str, str] = {}
        self._seat_to_token: dict[str, str] = {}
        self._spectators: dict[ServerConnection, dict[str, Any]] = {}
        self._ack_cache: dict[str, OrderedDict[str, dict[str, Any]]] = {}
        self._last_frames: dict[str, dict[str, Any]] = {}

    @property
    def bound_port(self) -> int:
        if self._ws_server is None or not self._ws_server.sockets:
            return self.port
        return self._ws_server.sockets[0].getsockname()[1]

    def _capabilities(self) -> dict[str, Any]:
        caps: dict[str, Any] = {}
        if self.error_recovery:
            caps["error_recovery"] = self.error_recovery
        if self.allow_reset:
            caps["reset"] = True
        if self.enable_http_data:
            caps["http_data"] = True
        return caps

    def _cache_ack(self, seat: str, action_id: str, ack: dict[str, Any]) -> None:
        bucket = self._ack_cache.setdefault(seat, OrderedDict())
        bucket[action_id] = dict(ack)
        bucket.move_to_end(action_id)
        while len(bucket) > self.max_ack_cache:
            bucket.popitem(last=False)

    async def _send_json(self, ws: ServerConnection, payload: dict[str, Any]) -> None:
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
        except websockets.ConnectionClosed:
            pass

    def _resolve_http_auth(self, request: Any) -> tuple[str | None, str] | Response:
        """Validate loopback Host, reject query tokens, and resolve Bearer token -> (seat, view)."""
        host_hdr = request.headers.get("Host", "")
        if not _is_loopback_host(host_hdr):
            return _http_resp(403, "Forbidden", b"Forbidden Host")

        parsed = urllib.parse.urlsplit(request.path)
        query = urllib.parse.parse_qs(parsed.query)
        if "token" in query or "seat_token" in query:
            return _http_resp(403, "Forbidden", b"Token MUST NOT appear in URL query; use Authorization: Bearer")

        auth = (request.headers.get("Authorization") or "").strip()
        if not auth.lower().startswith("bearer "):
            return _http_resp(401, "Unauthorized", b"Missing Authorization: Bearer token")
        token = auth[7:].strip()
        if not token:
            return _http_resp(401, "Unauthorized", b"Empty Bearer token")

        if (
            self.allow_omniscient
            and self.spectator_token
            and secrets.compare_digest(token, self.spectator_token)
        ):
            return None, "omniscient"
        seat = self._token_to_seat.get(token)
        if seat is not None:
            return seat, "player"
        return _http_resp(403, "Forbidden", b"Invalid Bearer token")

    async def _handle_debug_state(self, connection: ServerConnection, request: Any) -> Response:
        """Handle optional `POST /debug/state` (default-off, independent `debug_token`)."""
        host_hdr = request.headers.get("Host", "")
        if not _is_loopback_host(host_hdr):
            return _http_resp(403, "Forbidden", b"Forbidden Host")

        parsed = urllib.parse.urlsplit(request.path)
        query = urllib.parse.parse_qs(parsed.query)
        if "token" in query or "seat_token" in query or "debug_token" in query:
            return _http_resp(403, "Forbidden", b"Token MUST NOT appear in URL query; use Authorization: Bearer")

        if not self.allow_debug or not self.debug_token:
            return _http_resp(403, "Forbidden", b"Debug state endpoint is disabled")

        if getattr(request, "method", "GET") != "POST":
            return _http_resp(405, "Method Not Allowed", b"Use POST /debug/state")

        auth = (request.headers.get("Authorization") or "").strip()
        if not auth.lower().startswith("bearer "):
            return _http_resp(401, "Unauthorized", b"Missing Authorization: Bearer debug_token")
        token = auth[7:].strip()
        if not token:
            return _http_resp(401, "Unauthorized", b"Empty Bearer token")
        if not secrets.compare_digest(token, self.debug_token):
            return _http_resp(403, "Forbidden", b"Invalid debug token")

        if getattr(connection, "_http_body_too_large", False):
            return _http_resp(413, "Payload Too Large", b"Debug payload exceeds size limit")

        raw_body: bytes = getattr(connection, "_http_body", b"")
        try:
            patch = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _http_resp(400, "Bad Request", b"Request body must be valid UTF-8 JSON")
        if not isinstance(patch, dict):
            return _http_resp(400, "Bad Request", b"Request body must be a JSON object")

        async with self._lock:
            try:
                result, frames = self.game.apply_debug_state(patch)
            except ValueError as exc:
                return _http_resp(400, "Bad Request", str(exc).encode("utf-8"))
            if result is None:
                return _http_resp(501, "Not Implemented", b"Game adapter does not implement on_debug_state")
            if frames:
                await self._push_frames(frames)

        return _http_resp(
            200,
            "OK",
            json.dumps({"ok": True, "result": result}, ensure_ascii=False).encode("utf-8"),
            "application/json",
        )

    async def _process_request(self, connection: ServerConnection, request: Any) -> Response | None:
        """Guard WS Origin and serve optional same-port HTTP data-plane routes."""
        if request.headers.get("Upgrade", "").lower() == "websocket":
            origin = (request.headers.get("Origin") or "").strip()
            if origin:
                parsed_origin = urllib.parse.urlparse(origin)
                if parsed_origin.scheme != "http" or (parsed_origin.hostname or "").lower() not in (
                    "127.0.0.1",
                    "localhost",
                    "::1",
                ):
                    return _http_resp(403, "Forbidden", b"Forbidden Origin")
            return None

        parsed = urllib.parse.urlsplit(request.path)
        path = parsed.path

        if path == "/health":
            return _http_resp(200, "OK", json.dumps({"ok": True, "v": self.protocol_version}).encode("utf-8"), "application/json")

        if path == "/debug/state":
            return await self._handle_debug_state(connection, request)

        if not self.enable_http_data:
            return _http_resp(404, "Not Found", b"HTTP data plane disabled")

        auth_res = self._resolve_http_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        seat, view = auth_res

        if path.startswith("/assets/"):
            asset_id = path[len("/assets/") :]
            if not asset_id or "/" in asset_id or ".." in asset_id:
                return _http_resp(400, "Bad Request", b"Invalid asset id")
            try:
                res = self.game.get_http_asset(seat, view, asset_id)
            except PermissionError:
                return _http_resp(403, "Forbidden", b"Asset not visible to this seat")
            if res is None:
                return _http_resp(404, "Not Found", b"Asset not found")
            data, content_type = res
            if len(data) > self.max_asset_bytes:
                return _http_resp(413, "Payload Too Large", b"Asset exceeds size limit")
            return _http_resp(200, "OK", data, content_type)

        if path.startswith("/query/"):
            topic = path[len("/query/") :]
            if not topic or "/" in topic or ".." in topic:
                return _http_resp(400, "Bad Request", b"Invalid query topic")
            try:
                data_obj = self.game.get_http_query(seat, view, topic)
            except PermissionError:
                return _http_resp(403, "Forbidden", b"Query not permitted for this seat")
            if data_obj is None:
                return _http_resp(404, "Not Found", b"Query topic not found")
            return _http_resp(200, "OK", json.dumps(data_obj, ensure_ascii=False).encode("utf-8"), "application/json")

        if path == "/replay":
            if not self.allow_replay or self.game.phase != "finished":
                return _http_resp(403, "Forbidden", b"Replay is only available after match finishes")
            rep = self.game.get_replay()
            if rep is None:
                return _http_resp(404, "Not Found", b"Replay not available")
            return _http_resp(200, "OK", json.dumps(rep, ensure_ascii=False).encode("utf-8"), "application/json")

        return _http_resp(404, "Not Found", b"Not Found")

    async def start(self) -> None:
        self._ws_server = await websockets.serve(
            self._handle_client,
            self.host,
            self.port,
            process_request=self._process_request,
            create_connection=_make_http_connection_cls(self.max_debug_body_bytes),
        )

    async def stop(self) -> None:
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
            self._ws_server = None

    async def _push_frames(self, frames: dict[str, dict[str, Any]]) -> None:
        tasks = []
        for sid, frame in frames.items():
            self._last_frames[sid] = frame
            ws = self._connections.get(sid)
            if ws is not None:
                tasks.append(self._send_json(ws, frame))

        for spec_ws, meta in list(self._spectators.items()):
            spec_frame = self.game.build_spectator_frame(
                view=meta["view"],
                target_seat=meta.get("seat"),
            )
            tasks.append(self._send_json(spec_ws, spec_frame))

        if tasks:
            await asyncio.gather(*tasks)

    async def _handle_client(self, ws: ServerConnection) -> None:
        seat: str | None = None
        seat_token: str | None = None
        role = "player"
        try:
            raw_join = await ws.recv()
            try:
                join_msg = json.loads(raw_join)
            except (TypeError, json.JSONDecodeError):
                await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": "Handshake must be valid JSON."})
                return

            if not isinstance(join_msg, dict) or join_msg.get("type") != "join":
                await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": "Expected 'join' handshake."})
                return

            allowed_join_keys = {"type", "v", "name", "token", "role", "view", "seat"}
            extra = set(join_msg.keys()) - allowed_join_keys
            if extra:
                await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": f"Unexpected join field(s): {sorted(extra)}"})
                return

            client_v = join_msg.get("v")
            major = parse_major(client_v)
            if major != PROTOCOL_MAJOR:
                await self._send_json(
                    ws,
                    {
                        "type": "error",
                        "code": "version_mismatch",
                        "message": f"Server supports {PROTOCOL_MAJOR}.x, got {client_v!r}",
                    },
                )
                return

            role = join_msg.get("role", "player")
            if role not in ALLOWED_ROLES:
                await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": f"Invalid role: {role!r}"})
                return

            if role == "spectator":
                if not self.allow_spectators:
                    await self._send_json(ws, {"type": "error", "code": "spectator_disabled", "message": "Spectating is disabled."})
                    return
                req_view = join_msg.get("view", "public")
                if req_view not in ALLOWED_VIEWS:
                    await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": f"Invalid view: {req_view!r}"})
                    return
                provided_tok = join_msg.get("token")
                target_seat: str | None = None

                async with self._lock:
                    if req_view == "omniscient":
                        if (
                            not self.allow_omniscient
                            or not self.spectator_token
                            or not isinstance(provided_tok, str)
                            or not secrets.compare_digest(provided_tok, self.spectator_token)
                        ):
                            await self._send_json(
                                ws,
                                {"type": "error", "code": "spectator_view_denied", "message": "Omniscient spectator view is disabled or unauthorized."},
                            )
                            return
                    elif req_view == "seat":
                        target_seat = join_msg.get("seat")
                        is_admin = bool(
                            self.allow_omniscient
                            and self.spectator_token
                            and isinstance(provided_tok, str)
                            and secrets.compare_digest(provided_tok, self.spectator_token)
                        )
                        is_seat_owner = bool(
                            target_seat
                            and isinstance(provided_tok, str)
                            and provided_tok
                            and self._token_to_seat.get(provided_tok) == target_seat
                        )
                        if not target_seat or not (is_admin or is_seat_owner):
                            await self._send_json(
                                ws,
                                {"type": "error", "code": "spectator_view_denied", "message": "Seat spectator view requires matching seat and valid token."},
                            )
                            return

                    self._spectators[ws] = {"view": req_view, "seat": target_seat}
                    joined_reply: dict[str, Any] = {
                        "type": "joined",
                        "v": self.protocol_version,
                        "role": "spectator",
                        "view": req_view,
                    }
                    if target_seat:
                        joined_reply["seat"] = target_seat
                    if self.game.game_name:
                        joined_reply["game"] = self.game.game_name
                    await self._send_json(ws, joined_reply)
                    if self.game.phase != "waiting":
                        await self._send_json(ws, self.game.build_spectator_frame(view=req_view, target_seat=target_seat))

                # Spectators are strictly read-only.
                async for raw in ws:
                    await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Spectators are read-only."})
                return

            # Player join / reconnect
            provided_tok = join_msg.get("token")
            player_name = str(join_msg.get("name") or "Player")[:64]
            old_ws: ServerConnection | None = None
            start_frames: dict[str, dict[str, Any]] | None = None
            reconnect_frame: dict[str, Any] | None = None

            async with self._lock:
                if provided_tok:
                    existing_seat = self._token_to_seat.get(provided_tok)
                    if existing_seat is None:
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Unknown reconnect token."})
                        return
                    seat = existing_seat
                    seat_token = provided_tok
                    old_ws = self._connections.get(seat)
                    self._connections[seat] = ws
                    if self.game.phase != "waiting":
                        reconnect_frame = self.game.build_snapshot_frame(seat)
                else:
                    if self.game.is_full:
                        await self._send_json(ws, {"type": "error", "code": "seat_taken", "message": "All seats are currently occupied."})
                        return
                    seat = self.game.add_player(player_name)
                    seat_token = f"tok_{secrets.token_hex(16)}"
                    self._token_to_seat[seat_token] = seat
                    self._seat_to_token[seat] = seat_token
                    self._connections[seat] = ws
                    if self.game.is_full:
                        start_frames = self.game.start_game()

                joined_msg: dict[str, Any] = {
                    "type": "joined",
                    "v": self.protocol_version,
                    "seat": seat,
                    "token": seat_token,
                }
                if self.game.game_name:
                    joined_msg["game"] = self.game.game_name
                if self.game.rules:
                    joined_msg["rules"] = self.game.rules
                caps = self._capabilities()
                if caps:
                    joined_msg["capabilities"] = caps
                await self._send_json(ws, joined_msg)

            if old_ws is not None and old_ws is not ws:
                try:
                    await old_ws.close(code=4000, reason="replaced_by_reconnect")
                except Exception:
                    pass

            if reconnect_frame is not None:
                await self._send_json(ws, reconnect_frame)
            elif start_frames is not None:
                await self._push_frames(start_frames)

            # Main message loop
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": "Message must be valid JSON."})
                    continue

                if not isinstance(msg, dict):
                    await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": "Message must be a JSON object."})
                    continue

                mtype = msg.get("type")

                if mtype == "sync":
                    extra = set(msg.keys()) - {"type", "token"}
                    if extra:
                        await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": f"Unexpected sync field(s): {sorted(extra)}"})
                        continue
                    if "token" in msg and (
                        not isinstance(msg["token"], str)
                        or not seat_token
                        or not secrets.compare_digest(msg["token"], seat_token)
                    ):
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Invalid token on sync."})
                        continue
                    async with self._lock:
                        snap = self.game.build_snapshot_frame(seat)
                    await self._send_json(ws, snap)
                    continue

                if mtype == "reset":
                    extra = set(msg.keys()) - {"type", "token", "seed"}
                    if extra:
                        await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": f"Unexpected reset field(s): {sorted(extra)}"})
                        continue
                    if "token" in msg and (
                        not isinstance(msg["token"], str)
                        or not seat_token
                        or not secrets.compare_digest(msg["token"], seat_token)
                    ):
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Invalid token on reset."})
                        continue
                    if not self.allow_reset:
                        await self._send_json(ws, {"type": "error", "code": "reset_disabled", "message": "Reset is disabled on this server."})
                        continue
                    async with self._lock:
                        self._ack_cache.clear()
                        reset_frames = self.game.reset_game(seed=msg.get("seed"))
                    await self._push_frames(reset_frames)
                    continue

                if mtype == "action":
                    extra = set(msg.keys()) - {"type", "token", "id", "seq", "name", "params"}
                    aid = msg.get("id")
                    if extra:
                        await self._send_json(
                            ws,
                            {
                                "type": "ack",
                                "id": aid if isinstance(aid, str) else None,
                                "ok": False,
                                "code": "invalid_params",
                                "message": f"Unexpected action field(s): {sorted(extra)}",
                            },
                        )
                        continue
                    if not isinstance(aid, str) or not aid:
                        await self._send_json(
                            ws,
                            {"type": "ack", "id": None, "ok": False, "code": "invalid_params", "message": "Field 'id' must be a non-empty string."},
                        )
                        continue
                    if "token" in msg and (
                        not isinstance(msg["token"], str)
                        or not seat_token
                        or not secrets.compare_digest(msg["token"], seat_token)
                    ):
                        await self._send_json(
                            ws,
                            {"type": "ack", "id": aid, "ok": False, "code": "seat_invalid", "message": "Invalid token for this seat."},
                        )
                        continue

                    async with self._lock:
                        cached = self._ack_cache.get(seat, {}).get(aid)
                        if cached is not None:
                            dup = dict(cached)
                            dup["duplicate"] = True
                            await self._send_json(ws, dup)
                            continue

                        ok, code, message, new_frames = self.game.apply_action(
                            seat=seat,
                            seq=msg.get("seq"),
                            name=msg.get("name"),
                            params=msg.get("params", {}),
                        )
                        if ok:
                            ack: dict[str, Any] = {
                                "type": "ack",
                                "id": aid,
                                "ok": True,
                                "seq": new_frames[seat]["seq"],
                            }
                            self._cache_ack(seat, aid, ack)
                            await self._send_json(ws, ack)
                            await self._push_frames(new_frames)
                        else:
                            ack = {
                                "type": "ack",
                                "id": aid,
                                "ok": False,
                                "code": code or "illegal_action",
                                "message": message,
                            }
                            if self.error_recovery == "legal_list" and code in ("illegal_action", "invalid_params"):
                                last_f = self._last_frames.get(seat)
                                if isinstance(last_f, dict):
                                    ack["actions"] = list(last_f.get("actions") or [])
                            self._cache_ack(seat, aid, ack)
                            await self._send_json(ws, ack)
                    continue

                await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": f"Unsupported message type: {mtype!r}"})

        except websockets.ConnectionClosed:
            pass
        finally:
            if role == "spectator":
                async with self._lock:
                    self._spectators.pop(ws, None)
            elif seat is not None:
                async with self._lock:
                    if self._connections.get(seat) is ws:
                        del self._connections[seat]
