"""Pure GameJack (GJ) v1.0 WebSocket control-plane + same-port HTTP data-plane server."""

from __future__ import annotations

import asyncio
import hashlib
import http
import json
import math
import secrets
import urllib.parse
from collections import OrderedDict
from collections.abc import Generator
from typing import Any

import websockets
from websockets.asyncio.server import Server, ServerConnection
from websockets.datastructures import Headers
from websockets.exceptions import InvalidMessage
from websockets.http11 import (
    HeaderLineTooLong,
    Request,
    RequestLineTooLong,
    Response,
    TooManyHeaders,
    parse_headers,
    parse_line,
)
from websockets.protocol import CONNECTING, Protocol

from gamejack.adapter import GameAdapter
from gamejack.protocol import (
    ALLOWED_ERROR_RECOVERY,
    ALLOWED_ROLES,
    ALLOWED_THOUGHT_EXPOSURE,
    ALLOWED_VIEWS,
    MAX_ACTION_ID_LEN,
    MAX_INTENT_LEN,
    MAX_THOUGHT_LEN,
    PROTOCOL_MAJOR,
    PROTOCOL_VERSION,
    loads_strict,
    parse_major,
)


def _const_eq(a: Any, b: Any) -> bool:
    """Constant-time UTF-8 string equality (never raises TypeError on non-ASCII or non-str)."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _strip_thought_keys(obj: Any) -> Any:
    """Recursively remove 'thought' and 'thoughts' keys from player-bound payloads."""
    if isinstance(obj, dict):
        return {k: _strip_thought_keys(v) for k, v in obj.items() if k not in ("thought", "thoughts")}
    if isinstance(obj, list):
        return [_strip_thought_keys(item) for item in obj]
    return obj


def _sanitize_player_frame(frame: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed outbound guard guaranteeing player frames never carry thought/thoughts or top-level intent/intents."""
    if frame.get("role") == "spectator":
        return frame
    cleaned = _strip_thought_keys(frame)
    cleaned.pop("intent", None)
    cleaned.pop("intents", None)
    return cleaned


def _http_resp(
    status: int,
    reason: str,
    body: bytes,
    content_type: str = "text/plain; charset=utf-8",
    *,
    private: bool = False,
) -> Response:
    hdrs: list[tuple[str, str]] = [("Content-Type", content_type)]
    if private:
        hdrs.append(("Cache-Control", "private, no-store"))
    return Response(status, reason, Headers(hdrs), body)


def _single_header(headers: Any, name: str) -> str | None:
    """Return single header value, '' if absent, or None if duplicated."""
    vals = headers.get_all(name)
    if not vals:
        return ""
    if len(vals) != 1:
        return None
    return vals[0]


def _is_loopback_host(host_header: str | None) -> bool:
    if not host_header:
        return False
    raw = host_header.strip().lower()
    if not raw:
        return False
    if raw.startswith("["):
        if raw == "[::1]":
            return True
        if raw.startswith("[::1]:"):
            port = raw[6:]
            return port.isdigit()
        return False
    parts = raw.split(":")
    if len(parts) > 2:
        return False
    hostname = parts[0]
    if len(parts) == 2 and not parts[1].isdigit():
        return False
    return hostname in ("127.0.0.1", "localhost")


def _is_safe_http_segment(raw_segment: str) -> str | None:
    """URL-decode a path segment and reject traversal, separators, empty strings, and NUL bytes."""
    decoded = urllib.parse.unquote(raw_segment)
    if not decoded or "/" in decoded or "\\" in decoded or ".." in decoded or "\x00" in decoded:
        return None
    return decoded


def _action_digest(seq: Any, name: Any, params: Any) -> str:
    canonical = json.dumps(
        {"seq": seq, "name": name, "params": params},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _safe_close(ws: ServerConnection, code: int = 1000, reason: str = "") -> None:
    try:
        await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=2.0)
    except Exception:
        pass


def _make_http_connection_cls(max_post_bytes: int) -> type[ServerConnection]:
    """Create a `ServerConnection` subclass that reads bounded HTTP POST bodies on `/debug/state`."""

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
                        raw_cl = next(iter(unique_cl)).strip()
                        if not raw_cl or not (raw_cl.isascii() and raw_cl.isdigit()):
                            raise ValueError("invalid Content-Length header")
                        content_length = int(raw_cl)
                        if content_length > 0:
                            route_path = urllib.parse.urlsplit(path).path
                            if content_length > max_post_bytes:
                                self._http_body_too_large = True
                            elif method == "POST" and route_path == "/debug/state":
                                self._http_body = bytes((yield from proto.reader.read_exact(content_length)))
                            else:
                                # Consume bounded body on non-debug routes so _process_request can return 405 cleanly.
                                yield from proto.reader.read_exact(content_length)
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
        expose_thoughts: str | None = None,
        max_thought_len: int | None = MAX_THOUGHT_LEN,
        max_intent_len: int | None = MAX_INTENT_LEN,
        disconnect_timeout: float | None = 60.0,
        max_spectators: int = 32,
        send_timeout: float = 2.0,
        max_asset_bytes: int = 2 * 1024 * 1024,
        max_debug_body_bytes: int = 64 * 1024,
        max_ack_cache: int = 512,
    ) -> None:
        if spectator_token and debug_token and _const_eq(spectator_token, debug_token):
            raise ValueError("debug_token MUST NOT equal spectator_token.")

        thought_mode = game_cls.expose_thoughts if expose_thoughts is None else expose_thoughts
        if thought_mode not in ALLOWED_THOUGHT_EXPOSURE:
            raise ValueError(
                f"Invalid expose_thoughts {thought_mode!r}; expected one of {sorted(ALLOWED_THOUGHT_EXPOSURE)}."
            )
        if max_thought_len is not None and (isinstance(max_thought_len, bool) or not isinstance(max_thought_len, int) or max_thought_len < 0):
            raise ValueError("max_thought_len must be None or a non-negative integer.")
        if max_intent_len is not None and (isinstance(max_intent_len, bool) or not isinstance(max_intent_len, int) or max_intent_len < 0):
            raise ValueError("max_intent_len must be None or a non-negative integer.")
        if disconnect_timeout is not None and (
            isinstance(disconnect_timeout, bool)
            or not isinstance(disconnect_timeout, (int, float))
            or not math.isfinite(float(disconnect_timeout))
            or float(disconnect_timeout) < 0.0
        ):
            raise ValueError("disconnect_timeout must be None or a non-negative finite number.")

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
        self.expose_thoughts = thought_mode
        self.max_thought_len = max_thought_len
        self.max_intent_len = max_intent_len
        self.disconnect_timeout = float(disconnect_timeout) if disconnect_timeout is not None else None
        self.max_spectators = max_spectators
        self.send_timeout = send_timeout
        self.max_asset_bytes = max_asset_bytes
        self.max_debug_body_bytes = max_debug_body_bytes
        self.max_ack_cache = max_ack_cache

        self._lock = asyncio.Lock()
        self._ws_server: Server | None = None
        self._connections: dict[str, ServerConnection] = {}
        self._token_to_seat: dict[str, str] = {}
        self._seat_to_token: dict[str, str] = {}
        self._spectators: dict[ServerConnection, dict[str, Any]] = {}
        self._ack_cache: dict[str, OrderedDict[str, tuple[str, dict[str, Any]]]] = {}
        self._last_frames: dict[str, dict[str, Any]] = {}
        self._last_thoughts: dict[str, str] = {}
        self._last_intents: dict[str, str] = {}
        self._empty_since: float | None = None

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
        if self.expose_thoughts != "off":
            caps["thoughts"] = True
        return caps

    def _attach_spectator_thoughts(
        self,
        frame: dict[str, Any],
        view: str,
        target_seat: str | None = None,
    ) -> dict[str, Any]:
        """Attach spectator-only `thoughts` and `intents` per `expose_thoughts` policy; never mutates player frames."""
        if frame.get("role") != "spectator" or self.expose_thoughts == "off":
            return frame
        if not self._last_thoughts and not self._last_intents:
            return frame
        if view == "omniscient":
            thoughts = dict(self._last_thoughts)
            intents = dict(self._last_intents)
        elif view == "seat":
            thoughts = {target_seat: self._last_thoughts[target_seat]} if target_seat in self._last_thoughts else {}
            intents = {target_seat: self._last_intents[target_seat]} if target_seat in self._last_intents else {}
        elif view == "public" and self.expose_thoughts == "public":
            thoughts = dict(self._last_thoughts)
            intents = dict(self._last_intents)
        else:
            thoughts = {}
            intents = {}
        if thoughts or intents:
            out = dict(frame)
            if thoughts:
                out["thoughts"] = thoughts
            if intents:
                out["intents"] = intents
            return out
        return frame

    def _cache_ack(self, seat: str, action_id: str, digest: str, ack: dict[str, Any]) -> None:
        bucket = self._ack_cache.setdefault(seat, OrderedDict())
        bucket[action_id] = (digest, dict(ack))
        bucket.move_to_end(action_id)
        while len(bucket) > self.max_ack_cache:
            bucket.popitem(last=False)

    async def _send_json(self, ws: ServerConnection, payload: dict[str, Any]) -> bool:
        try:
            await asyncio.wait_for(
                ws.send(json.dumps(payload, ensure_ascii=False)),
                timeout=self.send_timeout,
            )
            return True
        except (websockets.ConnectionClosed, asyncio.TimeoutError, TimeoutError):
            return False

    def _build_push_batch(
        self,
        frames: dict[str, dict[str, Any]],
    ) -> tuple[list[tuple[ServerConnection, dict[str, Any]]], list[tuple[ServerConnection, dict[str, Any]]]]:
        """Capture outgoing player + spectator frames while holding `self._lock` (zero I/O)."""
        player_sends: list[tuple[ServerConnection, dict[str, Any]]] = []
        for sid, frame in frames.items():
            safe_frame = _sanitize_player_frame(frame)
            self._last_frames[sid] = safe_frame
            ws = self._connections.get(sid)
            if ws is not None:
                player_sends.append((ws, safe_frame))

        spectator_sends: list[tuple[ServerConnection, dict[str, Any]]] = []
        public_frame: dict[str, Any] | None = None
        public_failed = False
        for spec_ws, meta in list(self._spectators.items()):
            view = meta["view"]
            if view == "public":
                if public_failed:
                    continue
                if public_frame is None:
                    try:
                        public_frame = self._attach_spectator_thoughts(
                            self.game.build_spectator_frame(view="public"),
                            view="public",
                        )
                    except Exception:
                        public_failed = True
                        continue
                spectator_sends.append((spec_ws, public_frame))
            else:
                try:
                    spec_frame = self._attach_spectator_thoughts(
                        self.game.build_spectator_frame(
                            view=view,
                            target_seat=meta.get("seat"),
                        ),
                        view=view,
                        target_seat=meta.get("seat"),
                    )
                except Exception:
                    continue
                spectator_sends.append((spec_ws, spec_frame))

        return player_sends, spectator_sends

    async def _deliver_batch(
        self,
        player_sends: list[tuple[ServerConnection, dict[str, Any]]],
        spectator_sends: list[tuple[ServerConnection, dict[str, Any]]],
    ) -> None:
        """Deliver prebuilt frames outside `self._lock`; drop slow/dead spectators."""
        all_targets = player_sends + spectator_sends
        if not all_targets:
            return
        results = await asyncio.gather(
            *(self._send_json(ws, payload) for ws, payload in all_targets),
            return_exceptions=True,
        )
        offset = len(player_sends)
        stale_specs: list[ServerConnection] = []
        for i, (spec_ws, _) in enumerate(spectator_sends):
            res = results[offset + i]
            if res is not True:
                stale_specs.append(spec_ws)
        if stale_specs:
            async with self._lock:
                for spec_ws in stale_specs:
                    self._spectators.pop(spec_ws, None)
            for spec_ws in stale_specs:
                asyncio.create_task(_safe_close(spec_ws, code=1011, reason="slow_consumer"))

    def _resolve_http_auth(self, request: Any) -> tuple[str | None, str] | Response:
        """Validate loopback Host, reject query tokens, and resolve Bearer token -> (seat, view)."""
        host_hdr = _single_header(request.headers, "Host")
        if not _is_loopback_host(host_hdr):
            return _http_resp(403, "Forbidden", b"Forbidden Host")

        parsed = urllib.parse.urlsplit(request.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "token" in query or "seat_token" in query:
            return _http_resp(403, "Forbidden", b"Token MUST NOT appear in URL query; use Authorization: Bearer")

        auth = (_single_header(request.headers, "Authorization") or "").strip()
        if not auth.lower().startswith("bearer "):
            return _http_resp(401, "Unauthorized", b"Missing Authorization: Bearer token")
        token = auth[7:].strip()
        if not token:
            return _http_resp(401, "Unauthorized", b"Empty Bearer token")

        if self.allow_omniscient and self.spectator_token and _const_eq(token, self.spectator_token):
            return None, "omniscient"
        seat = self._token_to_seat.get(token)
        if seat is not None:
            return seat, "player"
        return _http_resp(403, "Forbidden", b"Invalid Bearer token")

    async def _handle_debug_state(self, connection: ServerConnection, request: Any) -> Response:
        """Handle optional `POST /debug/state` (default-off, independent `debug_token`)."""
        host_hdr = _single_header(request.headers, "Host")
        if not _is_loopback_host(host_hdr):
            return _http_resp(403, "Forbidden", b"Forbidden Host")

        parsed = urllib.parse.urlsplit(request.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "token" in query or "seat_token" in query or "debug_token" in query:
            return _http_resp(403, "Forbidden", b"Token MUST NOT appear in URL query; use Authorization: Bearer")

        if not self.allow_debug or not self.debug_token:
            return _http_resp(403, "Forbidden", b"Debug state endpoint is disabled")

        if getattr(request, "method", "GET") != "POST":
            return _http_resp(405, "Method Not Allowed", b"Use POST /debug/state")

        auth = (_single_header(request.headers, "Authorization") or "").strip()
        if not auth.lower().startswith("bearer "):
            return _http_resp(401, "Unauthorized", b"Missing Authorization: Bearer debug_token")
        token = auth[7:].strip()
        if not token:
            return _http_resp(401, "Unauthorized", b"Empty Bearer token")
        if not _const_eq(token, self.debug_token):
            return _http_resp(403, "Forbidden", b"Invalid debug token")

        if getattr(connection, "_http_body_too_large", False):
            return _http_resp(413, "Payload Too Large", b"Debug payload exceeds size limit")

        raw_body: bytes = getattr(connection, "_http_body", b"")
        try:
            patch = loads_strict(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError, json.JSONDecodeError):
            return _http_resp(400, "Bad Request", b"Request body must be valid UTF-8 JSON")
        if not isinstance(patch, dict):
            return _http_resp(400, "Bad Request", b"Request body must be a JSON object")

        player_sends: list[tuple[ServerConnection, dict[str, Any]]] = []
        spectator_sends: list[tuple[ServerConnection, dict[str, Any]]] = []
        async with self._lock:
            try:
                result, frames = self.game.apply_debug_state(patch)
            except ValueError:
                return _http_resp(400, "Bad Request", b"Invalid debug state patch")
            except Exception:
                return _http_resp(500, "Internal Server Error", b"Internal server error")
            if result is None:
                return _http_resp(501, "Not Implemented", b"Game adapter does not implement on_debug_state")
            if frames:
                player_sends, spectator_sends = self._build_push_batch(frames)

        if player_sends or spectator_sends:
            await self._deliver_batch(player_sends, spectator_sends)

        return _http_resp(
            200,
            "OK",
            json.dumps({"ok": True, "result": result}, ensure_ascii=False).encode("utf-8"),
            "application/json",
            private=True,
        )

    async def _process_request(self, connection: ServerConnection, request: Any) -> Response | None:
        """Guard WS Origin and serve optional same-port HTTP data-plane routes."""
        if request.headers.get("Upgrade", "").lower() == "websocket":
            host_hdr = _single_header(request.headers, "Host")
            if not _is_loopback_host(host_hdr):
                return _http_resp(403, "Forbidden", b"Forbidden Host")
            origin = (_single_header(request.headers, "Origin") or "").strip()
            if origin:
                parsed_origin = urllib.parse.urlparse(origin)
                if parsed_origin.scheme != "http" or (parsed_origin.hostname or "").lower() not in (
                    "127.0.0.1",
                    "localhost",
                    "::1",
                ):
                    return _http_resp(403, "Forbidden", b"Forbidden Origin")
            return None

        host_hdr = _single_header(request.headers, "Host")
        if not _is_loopback_host(host_hdr):
            return _http_resp(403, "Forbidden", b"Forbidden Host")

        parsed = urllib.parse.urlsplit(request.path)
        path = parsed.path
        method = getattr(request, "method", "GET")

        if path == "/health":
            if method != "GET":
                return _http_resp(405, "Method Not Allowed", b"Use GET /health")
            return _http_resp(
                200,
                "OK",
                json.dumps({"ok": True, "v": self.protocol_version}).encode("utf-8"),
                "application/json",
            )

        if path == "/debug/state":
            return await self._handle_debug_state(connection, request)

        if not self.enable_http_data:
            return _http_resp(404, "Not Found", b"HTTP data plane disabled")

        if method != "GET":
            return _http_resp(405, "Method Not Allowed", b"Use GET for HTTP data plane routes")

        auth_res = self._resolve_http_auth(request)
        if isinstance(auth_res, Response):
            return auth_res
        seat, view = auth_res

        if path.startswith("/assets/"):
            asset_id = _is_safe_http_segment(path[len("/assets/") :])
            if asset_id is None:
                return _http_resp(400, "Bad Request", b"Invalid asset id")
            async with self._lock:
                try:
                    res = self.game.get_http_asset(seat, view, asset_id)
                except PermissionError:
                    return _http_resp(403, "Forbidden", b"Asset not visible to this seat")
                except Exception:
                    return _http_resp(500, "Internal Server Error", b"Internal server error")
            if res is None:
                return _http_resp(404, "Not Found", b"Asset not found")
            data, content_type = res
            if len(data) > self.max_asset_bytes:
                return _http_resp(413, "Payload Too Large", b"Asset exceeds size limit")
            return _http_resp(200, "OK", data, content_type, private=True)

        if path.startswith("/query/"):
            topic = _is_safe_http_segment(path[len("/query/") :])
            if topic is None:
                return _http_resp(400, "Bad Request", b"Invalid query topic")
            async with self._lock:
                try:
                    data_obj = self.game.get_http_query(seat, view, topic)
                except PermissionError:
                    return _http_resp(403, "Forbidden", b"Query not permitted for this seat")
                except Exception:
                    return _http_resp(500, "Internal Server Error", b"Internal server error")
            if data_obj is None:
                return _http_resp(404, "Not Found", b"Query topic not found")
            body = json.dumps(data_obj, ensure_ascii=False).encode("utf-8")
            if len(body) > self.max_asset_bytes:
                return _http_resp(413, "Payload Too Large", b"Query response exceeds size limit")
            return _http_resp(200, "OK", body, "application/json", private=True)

        if path == "/replay":
            async with self._lock:
                if not self.allow_replay or self.game.phase != "finished":
                    return _http_resp(403, "Forbidden", b"Replay is only available after match finishes")
                try:
                    rep = self.game.get_replay()
                except Exception:
                    return _http_resp(500, "Internal Server Error", b"Internal server error")
            if rep is None:
                return _http_resp(404, "Not Found", b"Replay not available")
            body = json.dumps(rep, ensure_ascii=False).encode("utf-8")
            if len(body) > self.max_asset_bytes:
                return _http_resp(413, "Payload Too Large", b"Replay exceeds size limit")
            return _http_resp(200, "OK", body, "application/json", private=True)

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

    async def _handle_client(self, ws: ServerConnection) -> None:
        seat: str | None = None
        seat_token: str | None = None
        role = "player"
        try:
            raw_join = await ws.recv()
            try:
                join_msg = loads_strict(raw_join)
            except (TypeError, ValueError, RecursionError, json.JSONDecodeError):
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

            if "token" in join_msg and not isinstance(join_msg["token"], str):
                await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": "Field 'token' must be a string."})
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

            if role == "player" and ("view" in join_msg or "seat" in join_msg):
                await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": "Player join MUST NOT specify 'view' or 'seat'."})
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
                joined_reply: dict[str, Any] | None = None
                init_spec_frame: dict[str, Any] | None = None
                err_reply: dict[str, Any] | None = None

                async with self._lock:
                    if len(self._spectators) >= self.max_spectators:
                        err_reply = {"type": "error", "code": "spectator_limit", "message": "Spectator capacity reached."}
                    elif req_view == "omniscient":
                        if not self.allow_omniscient or not self.spectator_token or not _const_eq(provided_tok, self.spectator_token):
                            err_reply = {
                                "type": "error",
                                "code": "spectator_view_denied",
                                "message": "Omniscient spectator view is disabled or unauthorized.",
                            }
                    elif req_view == "seat":
                        target_seat = join_msg.get("seat")
                        has_read_only_token = bool(self.spectator_token and _const_eq(provided_tok, self.spectator_token))
                        if not target_seat or target_seat not in self.game.players or not has_read_only_token:
                            err_reply = {
                                "type": "error",
                                "code": "spectator_view_denied",
                                "message": "Seat spectator view requires matching seat and read-only spectator_token.",
                            }

                    if err_reply is None:
                        self._spectators[ws] = {"view": req_view, "seat": target_seat}
                        joined_reply = {
                            "type": "joined",
                            "v": self.protocol_version,
                            "role": "spectator",
                            "view": req_view,
                        }
                        if target_seat:
                            joined_reply["seat"] = target_seat
                        if self.game.game_name:
                            joined_reply["game"] = self.game.game_name
                        if self.game.phase != "waiting":
                            try:
                                init_spec_frame = self._attach_spectator_thoughts(
                                    self.game.build_spectator_frame(view=req_view, target_seat=target_seat),
                                    view=req_view,
                                    target_seat=target_seat,
                                )
                            except Exception:
                                self._spectators.pop(ws, None)
                                err_reply = {"type": "error", "code": "internal_error", "message": "Failed to build spectator frame."}

                if err_reply is not None:
                    await self._send_json(ws, err_reply)
                    return

                assert joined_reply is not None
                await self._send_json(ws, joined_reply)
                if init_spec_frame is not None:
                    await self._send_json(ws, init_spec_frame)

                # Spectators are read-only, except for `sync` snapshots of their authorized view.
                async for raw in ws:
                    try:
                        smsg = loads_strict(raw)
                    except (TypeError, ValueError, RecursionError, json.JSONDecodeError):
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Spectators are read-only."})
                        continue
                    if not isinstance(smsg, dict) or smsg.get("type") != "sync":
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Spectators are read-only."})
                        continue
                    extra_s = set(smsg.keys()) - {"type", "token"}
                    if extra_s:
                        await self._send_json(
                            ws,
                            {"type": "error", "code": "invalid_message", "message": f"Unexpected sync field(s): {sorted(extra_s)}"},
                        )
                        continue
                    if "token" in smsg and req_view in ("seat", "omniscient") and not _const_eq(smsg["token"], self.spectator_token):
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Invalid token on sync."})
                        continue
                    spec_snap: dict[str, Any] | None = None
                    spec_err: dict[str, Any] | None = None
                    async with self._lock:
                        if self.game.phase == "waiting":
                            spec_snap = {
                                "type": "frame",
                                "seq": 0,
                                "phase": "waiting",
                                "role": "spectator",
                                "view": req_view,
                                "state": {},
                                "actions": [],
                            }
                            if target_seat:
                                spec_snap["seat"] = target_seat
                        else:
                            try:
                                spec_snap = self._attach_spectator_thoughts(
                                    self.game.build_spectator_frame(view=req_view, target_seat=target_seat),
                                    view=req_view,
                                    target_seat=target_seat,
                                )
                            except Exception:
                                spec_err = {"type": "error", "code": "internal_error", "message": "Failed to build spectator frame."}
                    await self._send_json(ws, spec_err if spec_err is not None else spec_snap)  # type: ignore[arg-type]
                return

            # Player join / reconnect
            provided_tok = join_msg.get("token")
            player_name = str(join_msg.get("name") or "Player")[:64]
            old_ws: ServerConnection | None = None
            reconnect_frame: dict[str, Any] | None = None
            player_sends: list[tuple[ServerConnection, dict[str, Any]]] = []
            spectator_sends: list[tuple[ServerConnection, dict[str, Any]]] = []
            joined_msg: dict[str, Any] | None = None
            join_err: dict[str, Any] | None = None

            async with self._lock:
                if provided_tok:
                    existing_seat = self._token_to_seat.get(provided_tok)
                    if existing_seat is None:
                        join_err = {"type": "error", "code": "seat_invalid", "message": "Unknown reconnect token."}
                    else:
                        if self.game.phase != "waiting":
                            try:
                                reconnect_frame = _sanitize_player_frame(self.game.build_snapshot_frame(existing_seat))
                            except Exception:
                                join_err = {"type": "error", "code": "internal_error", "message": "Failed to build snapshot frame."}
                        if join_err is None:
                            seat = existing_seat
                            seat_token = provided_tok
                            old_ws = self._connections.get(seat)
                            self._connections[seat] = ws
                            self._empty_since = None
                else:
                    abandoned = (
                        self.disconnect_timeout is not None
                        and self._empty_since is not None
                        and (asyncio.get_running_loop().time() - self._empty_since) >= self.disconnect_timeout
                    )
                    if self.game.is_full and not self._connections and (self.game.phase == "finished" or abandoned):
                        self.game = self._game_cls()
                        self._token_to_seat.clear()
                        self._seat_to_token.clear()
                        self._ack_cache.clear()
                        self._last_frames.clear()
                        self._last_thoughts.clear()
                        self._last_intents.clear()
                        self._empty_since = None
                    if self.game.is_full:
                        join_err = {"type": "error", "code": "seat_taken", "message": "All seats are currently occupied."}
                    else:
                        seat = self.game.add_player(player_name)
                        seat_token = f"tok_{secrets.token_hex(16)}"
                        self._token_to_seat[seat_token] = seat
                        self._seat_to_token[seat] = seat_token
                        self._connections[seat] = ws
                        self._empty_since = None
                        if self.game.is_full:
                            try:
                                start_frames = self.game.start_game()
                                player_sends, spectator_sends = self._build_push_batch(start_frames)
                            except Exception:
                                # Roll back the seat so a failing on_start does not brick the room.
                                self.game.players.pop(seat, None)
                                self.game._seqs.pop(seat, None)
                                self.game._last_actions.pop(seat, None)
                                self._token_to_seat.pop(seat_token, None)
                                self._seat_to_token.pop(seat, None)
                                self._connections.pop(seat, None)
                                self.game.phase = "waiting"
                                seat = None
                                seat_token = None
                                join_err = {"type": "error", "code": "internal_error", "message": "Failed to start game."}

                if join_err is None:
                    joined_msg = {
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

            if join_err is not None:
                await self._send_json(ws, join_err)
                return

            if old_ws is not None and old_ws is not ws:
                asyncio.create_task(_safe_close(old_ws, code=4000, reason="replaced_by_reconnect"))

            assert joined_msg is not None
            await self._send_json(ws, joined_msg)

            if reconnect_frame is not None:
                await self._send_json(ws, reconnect_frame)
            elif player_sends or spectator_sends:
                await self._deliver_batch(player_sends, spectator_sends)

            # Main message loop
            async for raw in ws:
                try:
                    msg = loads_strict(raw)
                except (TypeError, ValueError, RecursionError, json.JSONDecodeError):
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
                    if "token" in msg and not _const_eq(msg["token"], seat_token):
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Invalid token on sync."})
                        continue
                    snap: dict[str, Any] | None = None
                    sync_err: dict[str, Any] | None = None
                    async with self._lock:
                        if self._connections.get(seat) is not ws:
                            return
                        try:
                            snap = _sanitize_player_frame(self.game.build_snapshot_frame(seat))
                        except Exception:
                            sync_err = {"type": "error", "code": "internal_error", "message": "Failed to build snapshot frame."}
                    await self._send_json(ws, sync_err if sync_err is not None else snap)  # type: ignore[arg-type]
                    continue

                if mtype == "reset":
                    extra = set(msg.keys()) - {"type", "token", "seed"}
                    if extra:
                        await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": f"Unexpected reset field(s): {sorted(extra)}"})
                        continue
                    if "token" in msg and not _const_eq(msg["token"], seat_token):
                        await self._send_json(ws, {"type": "error", "code": "seat_invalid", "message": "Invalid token on reset."})
                        continue
                    if "seed" in msg and msg["seed"] is not None:
                        seed_val = msg["seed"]
                        if not isinstance(seed_val, (int, str)) or isinstance(seed_val, bool):
                            await self._send_json(ws, {"type": "error", "code": "invalid_message", "message": "Field 'seed' must be an integer or string."})
                            continue
                    if not self.allow_reset:
                        await self._send_json(ws, {"type": "error", "code": "reset_disabled", "message": "Reset is disabled on this server."})
                        continue
                    r_players: list[tuple[ServerConnection, dict[str, Any]]] = []
                    r_specs: list[tuple[ServerConnection, dict[str, Any]]] = []
                    reset_err: dict[str, Any] | None = None
                    async with self._lock:
                        if self._connections.get(seat) is not ws:
                            return
                        if self.game.phase == "waiting":
                            reset_err = {"type": "error", "code": "invalid_message", "message": "Cannot reset before match starts."}
                        else:
                            try:
                                reset_frames = self.game.reset_game(seed=msg.get("seed"))
                                self._ack_cache.clear()
                                self._last_thoughts.clear()
                                self._last_intents.clear()
                                r_players, r_specs = self._build_push_batch(reset_frames)
                            except Exception:
                                reset_err = {"type": "error", "code": "internal_error", "message": "Failed to reset game."}
                    if reset_err is not None:
                        await self._send_json(ws, reset_err)
                    else:
                        await self._deliver_batch(r_players, r_specs)
                    continue

                if mtype == "action":
                    extra = set(msg.keys()) - {"type", "token", "id", "seq", "name", "params", "thought", "intent"}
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
                    if not isinstance(aid, str) or not aid or len(aid) > MAX_ACTION_ID_LEN:
                        await self._send_json(
                            ws,
                            {
                                "type": "ack",
                                "id": None,
                                "ok": False,
                                "code": "invalid_params",
                                "message": f"Field 'id' must be a non-empty string (<= {MAX_ACTION_ID_LEN} chars).",
                            },
                        )
                        continue
                    if "token" in msg and not _const_eq(msg["token"], seat_token):
                        await self._send_json(
                            ws,
                            {"type": "ack", "id": aid, "ok": False, "code": "seat_invalid", "message": "Invalid token for this seat."},
                        )
                        continue

                    if "seq" in msg and msg["seq"] is None:
                        await self._send_json(
                            ws,
                            {"type": "ack", "id": aid, "ok": False, "code": "invalid_params", "message": "Field 'seq' must be an integer when present, not null."},
                        )
                        continue
                    if "params" in msg and msg["params"] is None:
                        await self._send_json(
                            ws,
                            {"type": "ack", "id": aid, "ok": False, "code": "invalid_params", "message": "Field 'params' must be a JSON object, not null."},
                        )
                        continue
                    if "thought" in msg:
                        raw_thought = msg["thought"]
                        if not isinstance(raw_thought, str) or (
                            self.max_thought_len is not None and len(raw_thought) > self.max_thought_len
                        ):
                            limit_msg = f" (<= {self.max_thought_len} chars)" if self.max_thought_len is not None else ""
                            await self._send_json(
                                ws,
                                {
                                    "type": "ack",
                                    "id": aid,
                                    "ok": False,
                                    "code": "invalid_params",
                                    "message": f"Field 'thought' must be a string{limit_msg}.",
                                },
                            )
                            continue
                    if "intent" in msg:
                        raw_intent = msg["intent"]
                        if not isinstance(raw_intent, str) or (
                            self.max_intent_len is not None and len(raw_intent) > self.max_intent_len
                        ):
                            limit_msg = f" (<= {self.max_intent_len} chars)" if self.max_intent_len is not None else ""
                            await self._send_json(
                                ws,
                                {
                                    "type": "ack",
                                    "id": aid,
                                    "ok": False,
                                    "code": "invalid_params",
                                    "message": f"Field 'intent' must be a string{limit_msg}.",
                                },
                            )
                            continue
                    try:
                        digest = _action_digest(msg.get("seq"), msg.get("name"), msg.get("params", {}))
                    except (TypeError, ValueError):
                        await self._send_json(
                            ws,
                            {"type": "ack", "id": aid, "ok": False, "code": "invalid_params", "message": "Action payload must be valid JSON."},
                        )
                        continue

                    ack_to_send: dict[str, Any] | None = None
                    err_to_send: dict[str, Any] | None = None
                    p_sends: list[tuple[ServerConnection, dict[str, Any]]] = []
                    s_sends: list[tuple[ServerConnection, dict[str, Any]]] = []

                    async with self._lock:
                        if self._connections.get(seat) is not ws:
                            return
                        cached = self._ack_cache.get(seat, {}).get(aid)
                        if cached is not None:
                            cached_digest, cached_ack = cached
                            if cached_digest != digest:
                                ack_to_send = {
                                    "type": "ack",
                                    "id": aid,
                                    "ok": False,
                                    "code": "invalid_params",
                                    "message": "Action id reused with a different payload.",
                                }
                            else:
                                ack_to_send = dict(cached_ack)
                                ack_to_send["duplicate"] = True
                        else:
                            try:
                                ok, code, message, new_frames = self.game.apply_action(
                                    seat=seat,
                                    seq=msg.get("seq"),
                                    name=msg.get("name"),
                                    params=msg.get("params", {}),
                                )
                            except Exception:
                                err_to_send = {"type": "error", "code": "internal_error", "message": "Internal adapter error while applying action."}
                            else:
                                if ok:
                                    if self.expose_thoughts != "off":
                                        raw_t = msg.get("thought")
                                        if isinstance(raw_t, str) and raw_t.strip():
                                            self._last_thoughts[seat] = raw_t
                                        else:
                                            self._last_thoughts.pop(seat, None)
                                        raw_i = msg.get("intent")
                                        if isinstance(raw_i, str) and raw_i.strip():
                                            self._last_intents[seat] = raw_i
                                        else:
                                            self._last_intents.pop(seat, None)
                                    ack_to_send = {
                                        "type": "ack",
                                        "id": aid,
                                        "ok": True,
                                        "seq": new_frames[seat]["seq"],
                                    }
                                    self._cache_ack(seat, aid, digest, ack_to_send)
                                    p_sends, s_sends = self._build_push_batch(new_frames)
                                else:
                                    # Do NOT cache failed acks so transient errors (e.g. stale_frame) remain retryable.
                                    ack_to_send = {
                                        "type": "ack",
                                        "id": aid,
                                        "ok": False,
                                        "code": code or "illegal_action",
                                        "message": message,
                                    }
                                    if self.error_recovery == "legal_list" and code in ("illegal_action", "invalid_params"):
                                        last_f = self._last_frames.get(seat)
                                        if isinstance(last_f, dict):
                                            ack_to_send["actions"] = list(last_f.get("actions") or [])

                    if err_to_send is not None:
                        await self._send_json(ws, err_to_send)
                    else:
                        assert ack_to_send is not None
                        await self._send_json(ws, ack_to_send)
                        if p_sends or s_sends:
                            await self._deliver_batch(p_sends, s_sends)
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
                        if self.game.phase == "waiting" and seat in self.game.players:
                            self.game.players.pop(seat, None)
                            self.game._seqs.pop(seat, None)
                            self.game._last_actions.pop(seat, None)
                            if seat_token is not None:
                                self._token_to_seat.pop(seat_token, None)
                            self._seat_to_token.pop(seat, None)
                        elif self.game.is_full and self.game.phase != "waiting" and not self._connections:
                            self._empty_since = asyncio.get_running_loop().time()
