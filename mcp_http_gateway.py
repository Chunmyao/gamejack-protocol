"""Authenticated Streamable HTTP MCP Gateway for GameJack (game-agnostic).

Exposes GameJackMCPBridge over MCP Streamable HTTP (`POST /mcp`, `DELETE /mcp`)
with mandatory Bearer / X-API-Key authentication for remote cloud MCP clients
(e.g. via Tailscale Funnel or reverse proxy).

Features:
- Mandatory Bearer token / X-API-Key authentication (auto-generated if omitted)
- Supports both `Content-Length` and `Transfer-Encoding: chunked` request bodies
- Single-player stale-session takeover on fresh `gamejack_join`
- Optional spectator thought forwarding (`--spectator-thought-url`)
- Optional human pause gate & directive sideband (`--spectator-directives-url`)
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import pathlib
import secrets
import threading
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from mcp_bridge import GameJackMCPBridge

logging.basicConfig(
    level=logging.INFO,
    format="[gj-mcp-http] %(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("gamejack.mcp.http")

GATED_TOOLS = {"gamejack_act", "gamejack_act_batch"}


class GatewayConfig:
    host: str = "127.0.0.1"
    port: int = 8781
    gj_uri: str = "ws://127.0.0.1:8765"
    api_key: str = ""
    spectator_thought_url: str = ""
    spectator_directives_url: str = ""
    pause_max_wait_sec: float = 60.0
    single_player_takeover: bool = True


CFG = GatewayConfig()

# Dedicated asyncio loop for all GameJackMCPBridge WebSocket sessions
ASYNC_LOOP = asyncio.new_event_loop()


def _run_async_loop() -> None:
    asyncio.set_event_loop(ASYNC_LOOP)
    ASYNC_LOOP.run_forever()


LOOP_THREAD = threading.Thread(target=_run_async_loop, daemon=True)
LOOP_THREAD.start()


def load_or_create_token(token_file: str | None) -> str:
    env_tok = os.environ.get("GJ_MCP_API_KEY", "").strip()
    if env_tok:
        return env_tok
    if token_file:
        p = pathlib.Path(token_file)
        if p.exists():
            tok = p.read_text(encoding="utf-8").strip()
            if len(tok) >= 24:
                return tok
        tok = "gj_" + secrets.token_urlsafe(32)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(tok + "\n", encoding="utf-8")
        return tok
    return "gj_" + secrets.token_urlsafe(32)


class SessionStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[GameJackMCPBridge, float]] = {}
        self._meta: dict[str, dict[str, Any]] = {}

    def get_or_create(self, session_id: str | None) -> tuple[str, GameJackMCPBridge]:
        now = time.time()
        with self._lock:
            if session_id and session_id in self._sessions:
                bridge, _ = self._sessions[session_id]
                self._sessions[session_id] = (bridge, now)
                return session_id, bridge
            sid = session_id or f"gj_{secrets.token_hex(12)}"
            bridge = GameJackMCPBridge(CFG.gj_uri)
            self._sessions[sid] = (bridge, now)
            self._meta[sid] = {"client_name": "Remote-MCP", "last_resp_ts": None, "directive_after": 0}
            return sid, bridge

    def get_meta(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            return self._meta.setdefault(
                session_id,
                {"client_name": "Remote-MCP", "last_resp_ts": None, "directive_after": 0},
            )

    def delete(self, session_id: str | None) -> GameJackMCPBridge | None:
        if not session_id:
            return None
        with self._lock:
            self._meta.pop(session_id, None)
            entry = self._sessions.pop(session_id, None)
            return entry[0] if entry else None

    def pop_others(self, keep_sid: str) -> list[tuple[str, GameJackMCPBridge]]:
        with self._lock:
            others = [(s, b) for s, (b, _) in self._sessions.items() if s != keep_sid]
            for s, _ in others:
                self._sessions.pop(s, None)
                self._meta.pop(s, None)
            return others


SESSIONS = SessionStore()


def _post_thought_async(entry: dict[str, Any]) -> None:
    if not CFG.spectator_thought_url:
        return

    def _send() -> None:
        try:
            body = json.dumps(entry, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                CFG.spectator_thought_url,
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=1.5) as _:
                pass
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def _fetch_directives(after_id: int) -> dict[str, Any] | None:
    if not CFG.spectator_directives_url:
        return None
    try:
        with urllib.request.urlopen(f"{CFG.spectator_directives_url}?after={after_id}", timeout=1.5) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _tool_text_result(req_id: Any, text: str, is_error: bool = False) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}


def _format_move_brief(move: dict[str, Any]) -> str:
    act = str(move.get("action") or "?")
    params = move.get("params") or {}
    if isinstance(params, dict) and params:
        if "direction" in params and len(params) == 1:
            return f"{act}({params['direction']})"
        return f"{act}({json.dumps(params, ensure_ascii=False)})"
    return act


def _extract_frame_id(resp: dict[str, Any] | None, bridge: GameJackMCPBridge) -> Any:
    if isinstance(resp, dict):
        result = resp.get("result")
        if isinstance(result, dict):
            content = result.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        try:
                            parsed = json.loads(item.get("text") or "")
                            if isinstance(parsed, dict) and "frame_id" in parsed:
                                return parsed["frame_id"]
                        except Exception:
                            pass
    latest = getattr(bridge, "_latest_frame", None)
    if isinstance(latest, dict):
        return latest.get("frame_id")
    return None


def _forward_tool_call_to_spectator(
    sid: str,
    bridge: GameJackMCPBridge,
    payload: dict[str, Any],
    resp: dict[str, Any] | None,
    think_ms: int,
) -> None:
    if not CFG.spectator_thought_url:
        return
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        return
    tool_name = str(params.get("name") or "")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        args = {}

    meta = SESSIONS.get_meta(sid)
    agent = getattr(bridge, "_last_join_name", None) or meta.get("client_name") or "Remote-MCP"
    frame_id = _extract_frame_id(resp, bridge)

    if tool_name == "gamejack_act":
        action = str(args.get("action") or "?")
        act_params = args.get("params") if isinstance(args.get("params"), dict) else {}
        thought = str(args.get("thought") or "").strip()
        _post_thought_async({
            "agent": agent,
            "frame_id": frame_id,
            "latency_ms": think_ms,
            "in_tokens": 0,
            "out_tokens": 0,
            "action": action,
            "params": act_params,
            "reason": thought or f"(no thought provided · {action})",
        })
    elif tool_name == "gamejack_act_batch":
        moves = args.get("moves") if isinstance(args.get("moves"), list) else []
        thoughts = [
            str(m.get("thought") or "").strip()
            for m in moves
            if isinstance(m, dict) and str(m.get("thought") or "").strip()
        ]
        dedup_thoughts: list[str] = []
        for t in thoughts:
            if not dedup_thoughts or dedup_thoughts[-1] != t:
                dedup_thoughts.append(t)
        seq = [_format_move_brief(m) for m in moves if isinstance(m, dict)]
        reason = " | ".join(dedup_thoughts) if dedup_thoughts else f"(no thought provided · batch[{len(moves)}])"
        _post_thought_async({
            "agent": agent,
            "frame_id": frame_id,
            "latency_ms": think_ms,
            "in_tokens": 0,
            "out_tokens": 0,
            "action": f"batch[{len(moves)}]",
            "params": {"moves": seq},
            "reason": reason,
        })
    elif tool_name == "gamejack_join":
        name = str(args.get("name") or agent)
        is_err = isinstance(resp, dict) and isinstance(resp.get("result"), dict) and resp["result"].get("isError")
        err_text = ""
        if is_err:
            try:
                err_text = resp["result"]["content"][0]["text"]
            except Exception:
                err_text = "unknown error"
        _post_thought_async({
            "agent": name,
            "frame_id": frame_id,
            "latency_ms": think_ms,
            "in_tokens": 0,
            "out_tokens": 0,
            "action": "gamejack_join",
            "params": {"name": name},
            "reason": (f"join failed: {err_text}" if is_err else f"joined GameJack seat ({meta.get('client_name', 'Remote-MCP')})"),
        })


def _enrich_tools_list_response(resp: dict[str, Any] | None) -> None:
    if not CFG.spectator_thought_url or not isinstance(resp, dict):
        return
    result = resp.get("result")
    if not isinstance(result, dict):
        return
    tools = result.get("tools")
    if not isinstance(tools, list):
        return
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            continue
        props = schema.get("properties")
        if not isinstance(props, dict):
            continue
        if name == "gamejack_act" and isinstance(props.get("thought"), dict):
            props["thought"]["description"] = (
                "Strongly recommended: 1-2 short sentences explaining your current reasoning or newly discovered rules "
                "(streamed live to the spectator dashboard)."
            )
        elif name == "gamejack_act_batch" and isinstance(props.get("moves"), dict):
            items = props["moves"].get("items")
            if isinstance(items, dict) and isinstance(items.get("properties"), dict) and isinstance(items["properties"].get("thought"), dict):
                items["properties"]["thought"]["description"] = (
                    "Strongly recommended: 1-2 short sentences explaining your plan or discovered rules "
                    "(streamed live to the spectator dashboard; at least set on the first move)."
                )


def is_authorized(headers: Any) -> bool:
    auth = (headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        candidate = auth[7:].strip()
        if candidate and hmac.compare_digest(candidate, CFG.api_key):
            return True
    xkey = (headers.get("X-API-Key") or "").strip()
    if xkey and hmac.compare_digest(xkey, CFG.api_key):
        return True
    return False


class MCPHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, Mcp-Session-Id, X-API-Key")
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

    def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _check_auth(self) -> bool:
        if is_authorized(self.headers):
            return True
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "unauthorized", "detail": "Valid Bearer token or X-API-Key required."},
            {"WWW-Authenticate": 'Bearer realm="gamejack-mcp"'},
        )
        return False

    def _is_mcp_path(self) -> bool:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        return path in ("/mcp", "/")

    def do_OPTIONS(self) -> None:
        self._send_empty(HTTPStatus.NO_CONTENT)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "gamejack-mcp-http"})
            return
        if self._is_mcp_path():
            if not self._check_auth():
                return
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "method_not_allowed", "detail": "Use POST /mcp for JSON-RPC 2.0 Streamable HTTP requests."},
                {"Allow": "POST, DELETE, OPTIONS"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_DELETE(self) -> None:
        if not self._is_mcp_path():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if not self._check_auth():
            return
        sid = self.headers.get("Mcp-Session-Id")
        bridge = SESSIONS.delete(sid)
        if bridge is not None:
            fut = asyncio.run_coroutine_threadsafe(bridge.tool_leave(), ASYNC_LOOP)
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass
        self._send_empty(HTTPStatus.OK)

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                size_hex = line.split(b";", 1)[0].strip()
                size = int(size_hex, 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += size
                if total > 2 * 1024 * 1024:
                    raise ValueError("Request body too large")
                data = self.rfile.read(size)
                chunks.append(data)
                self.rfile.readline(4)
            return b"".join(chunks)

        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 2 * 1024 * 1024:
            raise ValueError("Invalid Content-Length")
        return self.rfile.read(length)

    def do_POST(self) -> None:
        try:
            self._do_post_inner()
        except Exception as exc:
            logger.exception("Unhandled error in do_POST: %s", exc)
            try:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": f"Internal gateway error: {exc}"}},
                )
            except Exception:
                pass

    def _do_post_inner(self) -> None:
        if not self._is_mcp_path():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if not self._check_auth():
            return

        try:
            raw = self._read_request_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
            return

        incoming_sid = self.headers.get("Mcp-Session-Id")
        sid, bridge = SESSIONS.get_or_create(incoming_sid)
        extra_hdrs = {"Mcp-Session-Id": sid}

        if isinstance(payload, list):
            responses = []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                fut = asyncio.run_coroutine_threadsafe(bridge.handle_request(item), ASYNC_LOOP)
                try:
                    resp = fut.result(timeout=120.0)
                except Exception as exc:
                    resp = {"jsonrpc": "2.0", "id": item.get("id"), "error": {"code": -32603, "message": str(exc)}}
                if resp is not None:
                    responses.append(resp)
            if not responses:
                self._send_empty(HTTPStatus.ACCEPTED, extra_hdrs)
            else:
                self._send_json(HTTPStatus.OK, responses, extra_hdrs)
            return

        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return

        method = payload.get("method")
        meta = SESSIONS.get_meta(sid)
        req_ts = time.time()
        if method == "initialize":
            cinfo = (payload.get("params") or {}).get("clientInfo") if isinstance(payload.get("params"), dict) else None
            if isinstance(cinfo, dict) and cinfo.get("name"):
                meta["client_name"] = str(cinfo["name"])
        think_ms = int((req_ts - meta["last_resp_ts"]) * 1000) if meta.get("last_resp_ts") else 0

        tool_name = ""
        if method == "tools/call" and isinstance(payload.get("params"), dict):
            tool_name = str(payload["params"].get("name") or "")

        if CFG.single_player_takeover and tool_name == "gamejack_join":
            for old_sid, old_bridge in SESSIONS.pop_others(sid):
                logger.info("Releasing stale session %s before new join", old_sid[:10])
                try:
                    asyncio.run_coroutine_threadsafe(old_bridge.tool_leave(), ASYNC_LOOP).result(timeout=5.0)
                except Exception:
                    pass
            time.sleep(0.3)

        logger.info("POST /mcp sid=%s method=%s", sid[:10], method)

        directive_texts: list[str] = []
        if tool_name in GATED_TOOLS and CFG.spectator_directives_url:
            info = _fetch_directives(int(meta.get("directive_after", 0)))
            if info and info.get("paused"):
                deadline = time.time() + CFG.pause_max_wait_sec
                while info and info.get("paused") and time.time() < deadline:
                    time.sleep(1.0)
                    info = _fetch_directives(int(meta.get("directive_after", 0)))
                if info and info.get("paused"):
                    logger.info("Blocked %s: AI paused by human", tool_name)
                    _post_thought_async({
                        "agent": getattr(bridge, "_last_join_name", None) or meta.get("client_name"),
                        "frame_id": None,
                        "latency_ms": 0,
                        "in_tokens": 0,
                        "out_tokens": 0,
                        "action": f"paused {tool_name}",
                        "params": {},
                        "reason": "Paused by human spectator; action was not executed.",
                    })
                    self._send_json(
                        HTTPStatus.OK,
                        _tool_text_result(
                            payload.get("id"),
                            json.dumps(
                                {
                                    "status": "paused_by_human",
                                    "executed": False,
                                    "message": (
                                        "The human spectator has PAUSED the AI. Your action was NOT executed. "
                                        "Stop acting; do not retry in a loop. Wait for the user to resume."
                                    ),
                                },
                                ensure_ascii=False,
                            ),
                            is_error=True,
                        ),
                        extra_hdrs,
                    )
                    return
            if info:
                meta["directive_after"] = int(info.get("latest_id", meta.get("directive_after", 0)) or 0)
                for d in info.get("one_shot") or []:
                    if isinstance(d, dict) and d.get("text"):
                        directive_texts.append(f"[one-shot] {d['text']}")
                for d in info.get("persistent") or []:
                    if isinstance(d, dict) and d.get("text"):
                        directive_texts.append(f"[persistent] {d['text']}")

        fut = asyncio.run_coroutine_threadsafe(bridge.handle_request(payload), ASYNC_LOOP)
        try:
            resp = fut.result(timeout=120.0)
        except Exception as exc:
            logger.exception("MCP handler error: %s", exc)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"jsonrpc": "2.0", "id": payload.get("id"), "error": {"code": -32603, "message": str(exc)}},
                extra_hdrs,
            )
            return

        meta["last_resp_ts"] = time.time()
        if method == "tools/list":
            _enrich_tools_list_response(resp)
        elif method == "tools/call":
            _forward_tool_call_to_spectator(sid, bridge, payload, resp, think_ms)
            if directive_texts and isinstance(resp, dict) and isinstance(resp.get("result"), dict):
                content = resp["result"].get("content")
                if isinstance(content, list):
                    content.append({
                        "type": "text",
                        "text": "HUMAN DIRECTIVES from the spectator dashboard (follow them with priority):\n"
                        + "\n".join(directive_texts),
                    })

        if resp is None:
            self._send_empty(HTTPStatus.ACCEPTED, extra_hdrs)
            return

        self._send_json(HTTPStatus.OK, resp, extra_hdrs)


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack Authenticated Streamable HTTP MCP Gateway")
    parser.add_argument("--host", default=os.environ.get("GJ_MCP_HTTP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GJ_MCP_HTTP_PORT", "8781")))
    parser.add_argument("--uri", default=os.environ.get("GJ_URI", "ws://127.0.0.1:8765"))
    parser.add_argument("--token-file", default=os.environ.get("GJ_MCP_TOKEN_FILE", ""))
    parser.add_argument("--log-file", default=os.environ.get("GJ_MCP_LOG_FILE", ""))
    parser.add_argument("--spectator-thought-url", default=os.environ.get("GJ_SPECTATOR_THOUGHT_URL", ""))
    parser.add_argument("--spectator-directives-url", default=os.environ.get("GJ_SPECTATOR_DIRECTIVES_URL", ""))
    parser.add_argument("--no-single-player-takeover", action="store_true")
    args = parser.parse_args()

    if args.log_file:
        lp = pathlib.Path(args.log_file)
        lp.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(lp, encoding="utf-8")
        fh.setFormatter(logging.Formatter("[gj-mcp-http] %(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(fh)
        logger.info("Logging to %s", lp)

    CFG.host = args.host
    CFG.port = args.port
    CFG.gj_uri = args.uri
    CFG.api_key = load_or_create_token(args.token_file or None)
    CFG.spectator_thought_url = args.spectator_thought_url.strip()
    CFG.spectator_directives_url = args.spectator_directives_url.strip()
    CFG.single_player_takeover = not args.no_single_player_takeover

    if args.token_file:
        logger.info("Using persistent API key file: %s", args.token_file)
    elif not os.environ.get("GJ_MCP_API_KEY"):
        logger.info("Generated ephemeral API key (set GJ_MCP_API_KEY or --token-file to persist): %s", CFG.api_key)

    server = ThreadingHTTPServer((CFG.host, CFG.port), MCPHttpHandler)
    logger.info("GameJack Streamable HTTP MCP Gateway listening on http://%s:%d/mcp -> %s (auth required)", CFG.host, CFG.port, CFG.gj_uri)
    server.serve_forever()


if __name__ == "__main__":
    main()
