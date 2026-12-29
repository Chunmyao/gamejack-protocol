"""GameJack (GJ) v0.4 — Unified WebSocket Game Server.

Hosts a GameJack room (`GameAdapter` / `game_factory`, defaulting to 2-player
Liar's Dice) on a single WebSocket port (default ws://127.0.0.1:8765) so AI
agents and accessibility voice shells connect to the exact same endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import secrets
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import websockets
from websockets.asyncio.server import Server, ServerConnection
from websockets.datastructures import Headers
from websockets.http11 import Response

from elite_poker_bridge import ElitePokerGameJackServer
from game_2048_adapter import Game2048Adapter
from game_core import INITIAL_DICE, PROTOCOL_VERSION, LiarsDiceGame
from game_wumpus import WumpusDungeonGame

try:
    from splendor_adapter import SplendorGameAdapter
except Exception:  # pragma: no cover - optional when third_party/splendor is absent
    SplendorGameAdapter = None  # type: ignore[assignment,misc]

WEB_CONSOLE_PATH = Path(__file__).with_name("web_console.html")
MAX_ACTION_ACKS_PER_SEAT = 256


def _is_compatible_v02_version(version: Any) -> bool:
    """Return True if `version` matches major version 0 (e.g. '0.2', '0.3')."""
    if not isinstance(version, str):
        return False
    parts = version.strip().split(".")
    return len(parts) == 2 and parts[0] == "0" and parts[1].isdigit()

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("gamejack.server")


class GameJackServer:
    """WebSocket server managing one GameJack 2-player table."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8765,
        initial_dice: int = INITIAL_DICE,
        game: Any | None = None,
        game_factory: Callable[[], Any] | None = None,
        protocol_version: str | None = None,
        allowed_spectator_views: set[str] | None = None,
        spectator_tokens: dict[str, str] | None = None,
        error_recovery: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self._game_factory = game_factory
        self.game: Any = game or (
            game_factory() if game_factory is not None else LiarsDiceGame(initial_dice=initial_dice)
        )
        self._protocol_override = protocol_version
        self.protocol_version: str = (
            protocol_version
            if protocol_version is not None
            else str(getattr(self.game, "protocol_version", PROTOCOL_VERSION))
        )
        self._is_v02: bool = not (
            self.protocol_version.startswith("0.1") or self.protocol_version == "gamejack/0.1"
        )
        self.spectator_tokens: dict[str, str] | None = (
            dict(spectator_tokens) if spectator_tokens is not None else None
        )
        if allowed_spectator_views is not None:
            self.allowed_spectator_views: set[str] = set(allowed_spectator_views)
        elif self.spectator_tokens is not None and "omniscient" in self.spectator_tokens.values():
            self.allowed_spectator_views = {"public", "omniscient"}
        else:
            # Secure by default: deny unauthenticated omniscient spectating.
            self.allowed_spectator_views = {"public"}
        self.error_recovery: str | None = (
            error_recovery if error_recovery in ("legal_list", "stop", "silent") else None
        )
        self._lock = asyncio.Lock()
        self._ws_server: Server | None = None
        self._connections: dict[str, ServerConnection] = {}  # seat_id -> ws
        self._token_to_seat: dict[str, str] = {}  # seat_token -> seat_id
        self._seat_to_token: dict[str, str] = {}  # seat_id -> seat_token
        self._spectators: dict[ServerConnection, dict[str, Any]] = {}
        self._last_spectator_frame: dict[str, Any] | None = None
        self._last_spectator_frames: dict[str, dict[str, Any]] = {}
        self._last_player_frames: dict[str, dict[str, Any]] = {}
        self._action_acks: dict[str, dict[str, dict[str, Any]]] = {}

    async def _process_request(self, _connection: ServerConnection, request: Any) -> Response | None:
        """Serve web_console.html on plain HTTP requests and guard WS Origin."""
        if request.headers.get("Upgrade", "").lower() == "websocket":
            origin = (request.headers.get("Origin") or "").strip()
            if origin:
                parsed = urllib.parse.urlparse(origin)
                if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
                    return Response(
                        403,
                        "Forbidden",
                        Headers([("Content-Type", "text/plain; charset=utf-8")]),
                        b"Forbidden Origin",
                    )
            return None
        path = request.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            if WEB_CONSOLE_PATH.is_file():
                body = WEB_CONSOLE_PATH.read_bytes()
                return Response(
                    200,
                    "OK",
                    Headers([("Content-Type", "text/html; charset=utf-8")]),
                    body,
                )
        return Response(
            404,
            "Not Found",
            Headers([("Content-Type", "text/plain; charset=utf-8")]),
            b"Not Found",
        )

    @property
    def bound_port(self) -> int:
        if self._ws_server is None or not self._ws_server.sockets:
            return self.port
        return self._ws_server.sockets[0].getsockname()[1]

    async def start(self) -> None:
        self._ws_server = await websockets.serve(
            self._handle_client,
            self.host,
            self.port,
            process_request=self._process_request,
        )
        logger.info(
            "GameJack (v%s) 已启动 | 网页控制台: http://%s:%d/ | WebSocket: ws://%s:%d",
            self.protocol_version,
            self.host,
            self.bound_port,
            self.host,
            self.bound_port,
        )

    async def stop(self) -> None:
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
            self._ws_server = None
            logger.info("GameJack 服务端已关闭。")

    async def _send_json(self, ws: ServerConnection, payload: dict[str, Any]) -> None:
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
        except websockets.ConnectionClosed:
            pass

    def _build_spectator_frame(
        self,
        frames: dict[str, dict[str, Any]],
        observed_action: dict[str, Any] | None = None,
        view: str = "omniscient",
        v02: bool = False,
    ) -> dict[str, Any] | None:
        if not frames:
            return None
        # Prefer the currently active seat's frame so active_available_actions is populated
        rep_frame: dict[str, Any] | None = None
        for f in frames.values():
            w = f.get("world") or {}
            if w.get("active_seat") and f.get("self", {}).get("id") == w.get("active_seat"):
                rep_frame = f
                break
        if rep_frame is None:
            rep_frame = next(iter(frames.values()))

        world = dict(rep_frame.get("world") or {})
        world.pop("seed", None)
        if world.get("game") == "2048" or (v02 and len(frames) == 1):
            summary_text = rep_frame.get("summary_text", "")
        else:
            status = world.get("status", "")
            parts = ["旁观视图"]
            if world.get("round") is not None:
                parts.append(f"第 {world['round']} 轮")
            if world.get("turn") is not None:
                parts.append(f"第 {world['turn']} 手")
            if world.get("active_seat"):
                parts.append(f"当前行动: {world['active_seat']}")
            elif status == "finished":
                winner = world.get("winner")
                parts.append(f"已结束（胜者: {winner}）" if winner else "已结束")
            bid = world.get("current_bid")
            if isinstance(bid, dict) and "quantity" in bid and "face" in bid:
                parts.append(f"当前叫点: {bid['quantity']}个{bid['face']}")
            opps = world.get("opponents")
            if isinstance(opps, list) and opps:
                parts.append(f"在场人数: {len(opps) + 1}")
            summary_text = " | ".join(parts)

        # In hidden-info games, sanitize events so a player's private hand never leaks to spectators
        if world.get("game") == "2048":
            events = list(rep_frame.get("events") or [])
        else:
            events = [
                ev for ev in (rep_frame.get("events") or [])
                if "你的手牌" not in str(ev.get("text", ""))
                and "新牌" not in str(ev.get("text", ""))
            ]

        spec_frame: dict[str, Any] = {
            "type": rep_frame.get("type", "semantic_frame"),
            "protocol": rep_frame.get("protocol", self.protocol_version),
            "frame_id": rep_frame.get("frame_id", 0),
            "spectator": True,
            "summary_text": summary_text,
            "self": {"id": "spectator", "private": {}, "public": {}},
            "world": world,
            "last_action": rep_frame.get("last_action", {"ok": True, "msg": ""}),
            "events": events,
            "available_actions": [],
            "active_available_actions": list(rep_frame.get("available_actions") or []),
        }
        if v02:
            spec_frame["spectator_view"] = view

        if view == "omniscient":
            if hasattr(self.game, "build_god_view"):
                god_view = self.game.build_god_view()
                if isinstance(god_view, dict):
                    god_view = {k: v for k, v in god_view.items() if k != "seed"}
                    spec_frame["god_view"] = god_view
            else:
                game_players = getattr(self.game, "players", None)
                if isinstance(game_players, dict) and game_players:
                    god_players = []
                    for p in game_players.values():
                        if hasattr(p, "dice") and hasattr(p, "seat_id"):
                            god_players.append(
                                {
                                    "id": p.seat_id,
                                    "name": getattr(p, "name", p.seat_id),
                                    "dice_count": getattr(p, "dice_count", len(p.dice)),
                                    "dice": list(p.dice),
                                }
                            )
                    if god_players:
                        spec_frame["god_view"] = {"players": god_players}

        if observed_action is not None:
            obs = dict(observed_action)
            if v02:
                obs.pop("thought", None)
            spec_frame["observed_action"] = obs
        return spec_frame

    def _cache_action_ack(self, seat_id: str, action_id: str, ack: dict[str, Any]) -> None:
        bucket = self._action_acks.setdefault(seat_id, {})
        bucket[action_id] = dict(ack)
        while len(bucket) > MAX_ACTION_ACKS_PER_SEAT:
            oldest_key = next(iter(bucket))
            del bucket[oldest_key]

    def _apply_action_v2_fallback(
        self,
        seat_id: str,
        frame_id: Any,
        action: Any,
        params: Any,
    ) -> tuple[bool, str | None, str, dict[str, dict[str, Any]]]:
        """Bridge a v0.1 game object into v0.2 (ok, error, detail, frames) semantics."""
        if seat_id not in getattr(self.game, "players", {}):
            return False, "seat_invalid", f"Unknown seat: {seat_id}", {}
        if not isinstance(frame_id, int) or isinstance(frame_id, bool):
            return False, "invalid_params", "Field 'frame_id' must be an integer.", {}
        ok, frames = self.game.apply_action(
            seat_id=seat_id,
            frame_id=frame_id,
            action=action,
            params=params,
        )
        if ok:
            return True, None, "", frames
        msg = str((frames.get(seat_id) or {}).get("last_action", {}).get("msg", "Rejected"))
        lower = msg.lower()
        if "frame_id" in lower or "过期" in msg:
            code = "stale_frame"
        elif "回合" in msg or "turn" in lower:
            code = "not_your_turn"
        elif "参数" in msg or "范围" in msg or "param" in lower:
            code = "invalid_params"
        else:
            code = "illegal_action"
        return False, code, msg, {}

    async def _push_frames(
        self,
        frames: dict[str, dict[str, Any]],
        *,
        broadcast_spectators: bool = True,
        observed_action: dict[str, Any] | None = None,
    ) -> None:
        tasks = []
        for seat_id, frame in frames.items():
            self._last_player_frames[seat_id] = frame
            ws = self._connections.get(seat_id)
            if ws is not None:
                tasks.append(self._send_json(ws, frame))

        if broadcast_spectators:
            public_frame = self._build_spectator_frame(
                frames, observed_action=observed_action, view="public", v02=self._is_v02
            )
            omni_frame = self._build_spectator_frame(
                frames, observed_action=observed_action, view="omniscient", v02=self._is_v02
            )
            if public_frame is not None:
                self._last_spectator_frames["public"] = public_frame
            if omni_frame is not None:
                self._last_spectator_frames["omniscient"] = omni_frame
                self._last_spectator_frame = omni_frame
            for spec_ws, meta in list(self._spectators.items()):
                target = public_frame if meta.get("view") == "public" else omni_frame
                if target is not None:
                    tasks.append(self._send_json(spec_ws, target))

        if tasks:
            await asyncio.gather(*tasks)

    async def _handle_client(self, ws: ServerConnection) -> None:
        seat_id: str | None = None
        seat_token: str | None = None
        is_spectator = False
        try:
            # 1. Handshake: expect {"type": "join" | "spectate", "name": "..."}
            raw_join = await ws.recv()
            try:
                join_msg = json.loads(raw_join)
            except (TypeError, json.JSONDecodeError):
                err = (
                    {"type": "error", "error": "invalid_message", "detail": "Handshake must be valid JSON."}
                    if self._is_v02
                    else {"type": "error", "msg": "握手消息必须是合法 JSON。"}
                )
                await self._send_json(ws, err)
                return

            if not isinstance(join_msg, dict) or join_msg.get("type") not in ("join", "spectate"):
                err = (
                    {"type": "error", "error": "invalid_message", "detail": "First message must be type='join' or type='spectate'."}
                    if self._is_v02
                    else {"type": "error", "msg": "首条消息必须是 type='join' 或 type='spectate'。"}
                )
                await self._send_json(ws, err)
                return

            if self._is_v02 and "protocol" in join_msg and join_msg["protocol"] is not None:
                req_proto = join_msg["protocol"]
                if not _is_compatible_v02_version(req_proto):
                    await self._send_json(
                        ws,
                        {
                            "type": "error",
                            "error": "version_mismatch",
                            "detail": f"Server supports protocol 0.x, got {req_proto!r}",
                        },
                    )
                    return

            player_name = str(join_msg.get("name", "")).strip() or "Anonymous"

            if join_msg.get("type") == "spectate":
                is_spectator = True
                view = str(join_msg.get("spectator_view") or "public").strip()
                if view not in self.allowed_spectator_views:
                    await self._send_json(
                        ws,
                        {
                            "type": "error",
                            "error": "spectator_view_denied",
                            "detail": f"Unsupported or unauthorized spectator_view: {view!r}",
                        },
                    )
                    return
                if self.spectator_tokens is not None:
                    spec_tok = join_msg.get("spectator_token")
                    granted: str | None = None
                    if isinstance(spec_tok, str) and spec_tok:
                        for tok_key, tok_view in self.spectator_tokens.items():
                            if hmac.compare_digest(spec_tok, tok_key):
                                granted = tok_view
                                break
                    if granted is None or (granted != view and granted != "omniscient"):
                        await self._send_json(
                            ws,
                            {
                                "type": "error",
                                "error": "spectator_view_denied",
                                "detail": "spectator_token is missing or does not permit requested view.",
                            },
                        )
                        return

                async with self._lock:
                    self._spectators[ws] = {"view": view, "v02": self._is_v02}
                    ack_spec = (
                        {
                            "type": "spectating",
                            "protocol": self.protocol_version,
                            "spectator_view": view,
                        }
                        if self._is_v02
                        else {
                            "type": "spectating",
                            "protocol": PROTOCOL_VERSION,
                            "role": "spectator",
                            "spectator_view": view,
                        }
                    )
                    await self._send_json(ws, ack_spec)
                    logger.info("旁观者加入 (%s): %s (当前旁观 %d 人)", view, player_name, len(self._spectators))
                    cached_spec = self._last_spectator_frames.get(view)
                    if cached_spec is not None:
                        await self._send_json(ws, cached_spec)

                # Spectators are strictly read-only
                async for _raw_msg in ws:
                    err = (
                        {"type": "error", "error": "read_only", "detail": "Spectators cannot submit actions."}
                        if self._is_v02
                        else {"type": "error", "msg": "旁观模式仅支持只读观看，不能提交动作。"}
                    )
                    await self._send_json(ws, err)
                return

            async with self._lock:
                req_reconnect_token = join_msg.get("seat_token") if self._is_v02 else None
                if req_reconnect_token is not None:
                    matched_seat = (
                        self._token_to_seat.get(req_reconnect_token)
                        if isinstance(req_reconnect_token, str) and req_reconnect_token
                        else None
                    )
                    if matched_seat is None:
                        await self._send_json(
                            ws,
                            {
                                "type": "error",
                                "error": "seat_invalid",
                                "detail": "Invalid or expired seat_token for reconnect.",
                            },
                        )
                        return
                    seat_id = matched_seat
                    seat_token = req_reconnect_token
                    old_ws = self._connections.get(seat_id)
                    self._connections[seat_id] = ws
                    if old_ws is not None and old_ws is not ws:
                        try:
                            await old_ws.close(code=4000, reason="Replaced by reconnect")
                        except Exception:
                            pass
                    joined_payload: dict[str, Any] = {
                        "type": "joined",
                        "seat_token": seat_token,
                        "seat_id": seat_id,
                        "protocol": self.protocol_version,
                    }
                    rules_summary = getattr(self.game, "rules_summary", None)
                    if isinstance(rules_summary, str) and rules_summary.strip():
                        joined_payload["rules_summary"] = rules_summary
                    if self.error_recovery:
                        joined_payload["capabilities"] = {"error_recovery": self.error_recovery}
                    await self._send_json(ws, joined_payload)
                    logger.info("玩家重连成功: %s (已接管会话)", seat_id)
                    if hasattr(self.game, "build_snapshot_frame"):
                        snap = self.game.build_snapshot_frame(seat_id)
                        self._last_player_frames[seat_id] = snap
                        await self._send_json(ws, snap)
                    elif seat_id in self._last_player_frames:
                        await self._send_json(ws, self._last_player_frames[seat_id])
                else:
                    if self.game.is_full:
                        err = (
                            {"type": "error", "error": "room_full", "detail": "房间已满。"}
                            if self._is_v02
                            else {"type": "error", "msg": "房间已满。"}
                        )
                        await self._send_json(ws, err)
                        return

                    seat_id = self.game.add_player(player_name)
                    seat_token = f"tok_{secrets.token_urlsafe(16)}"
                    self._connections[seat_id] = ws
                    self._token_to_seat[seat_token] = seat_id
                    self._seat_to_token[seat_id] = seat_token
                    self._action_acks[seat_id] = {}

                    joined_payload = {
                        "type": "joined",
                        "seat_token": seat_token,
                        "seat_id": seat_id,
                        "protocol": self.protocol_version if self._is_v02 else PROTOCOL_VERSION,
                    }
                    if self._is_v02:
                        rules_summary = getattr(self.game, "rules_summary", None)
                        if isinstance(rules_summary, str) and rules_summary.strip():
                            joined_payload["rules_summary"] = rules_summary
                        if self.error_recovery:
                            joined_payload["capabilities"] = {"error_recovery": self.error_recovery}
                    await self._send_json(ws, joined_payload)
                    logger.info("玩家加入: %s -> %s", player_name, seat_id)

                    if self.game.is_full:
                        frames = self.game.start_game()
                        await self._push_frames(frames, broadcast_spectators=True)
                        logger.info("玩家已齐，对局自动开始！")
                    else:
                        waiting_frame = self.game.build_waiting_frame(seat_id)
                        await self._push_frames({seat_id: waiting_frame}, broadcast_spectators=True)

            # 2. Main loop: process semantic_action messages
            async for raw_msg in ws:
                try:
                    msg = json.loads(raw_msg)
                except (TypeError, json.JSONDecodeError):
                    if self._is_v02:
                        await self._send_json(
                            ws,
                            {"type": "error", "error": "invalid_message", "detail": "Message must be valid JSON."},
                        )
                    else:
                        async with self._lock:
                            err_frame = self.game._reject(seat_id, "消息不是合法的 JSON 格式。")
                            await self._push_frames(err_frame, broadcast_spectators=False)
                    continue

                if not isinstance(msg, dict) or msg.get("type") != "semantic_action":
                    if self._is_v02:
                        await self._send_json(
                            ws,
                            {"type": "error", "error": "invalid_message", "detail": "Only type='semantic_action' is supported."},
                        )
                    else:
                        async with self._lock:
                            err_frame = self.game._reject(
                                seat_id, "仅支持 type='semantic_action' 消息。"
                            )
                            await self._push_frames(err_frame, broadcast_spectators=False)
                    continue

                if self._is_v02:
                    action_id = msg.get("action_id")
                    if not isinstance(action_id, str) or not action_id.strip():
                        await self._send_json(
                            ws,
                            {
                                "type": "action_ack",
                                "action_id": action_id,
                                "ok": False,
                                "error": "invalid_params",
                                "detail": "action_id must be a non-empty string.",
                            },
                        )
                        continue
                    provided_token = msg.get("seat_token")
                    if provided_token != seat_token:
                        await self._send_json(
                            ws,
                            {
                                "type": "action_ack",
                                "action_id": action_id,
                                "ok": False,
                                "error": "seat_invalid",
                                "detail": "seat_token is invalid or unauthorized for this seat.",
                            },
                        )
                        continue
                    async with self._lock:
                        cached_ack = self._action_acks.get(seat_id, {}).get(action_id)
                        if cached_ack is not None:
                            dup_ack = dict(cached_ack)
                            dup_ack["duplicate"] = True
                            await self._send_json(ws, dup_ack)
                            continue
                        if hasattr(self.game, "apply_action_v2"):
                            ok, err_code, detail, frames = self.game.apply_action_v2(
                                seat_id=seat_id,
                                frame_id=msg.get("frame_id"),
                                action=msg.get("action"),
                                params=msg.get("params", {}),
                            )
                        else:
                            ok, err_code, detail, frames = self._apply_action_v2_fallback(
                                seat_id=seat_id,
                                frame_id=msg.get("frame_id"),
                                action=msg.get("action"),
                                params=msg.get("params", {}),
                            )
                        if ok:
                            ack: dict[str, Any] = {
                                "type": "action_ack",
                                "action_id": action_id,
                                "ok": True,
                            }
                            self._cache_action_ack(seat_id, action_id, ack)
                            await self._send_json(ws, ack)
                            logger.info(
                                "动作生效 [%s] (%s): %s %s",
                                seat_id,
                                action_id,
                                msg.get("action"),
                                msg.get("params", {}),
                            )
                            observed = {
                                "from": seat_id,
                                "action": msg.get("action"),
                                "params": msg.get("params", {}),
                            }
                            await self._push_frames(
                                frames,
                                broadcast_spectators=True,
                                observed_action=observed,
                            )
                        else:
                            ack = {
                                "type": "action_ack",
                                "action_id": action_id,
                                "ok": False,
                                "error": err_code or "illegal_action",
                                "detail": detail,
                            }
                            if self.error_recovery == "legal_list":
                                last_f = self._last_player_frames.get(seat_id)
                                if isinstance(last_f, dict):
                                    ack["available_actions"] = list(last_f.get("available_actions") or [])
                            self._cache_action_ack(seat_id, action_id, ack)
                            await self._send_json(ws, ack)
                            logger.warning(
                                "动作拦截 [%s] (%s): %s -> %s (%s)",
                                seat_id,
                                action_id,
                                msg.get("action"),
                                err_code,
                                detail,
                            )
                    continue

                # Legacy v0.1 action handling
                provided_token = msg.get("seat_token")
                if provided_token != seat_token:
                    async with self._lock:
                        err_frame = self.game._reject(
                            seat_id, "seat_token 校验失败，拒绝越权操作。"
                        )
                        await self._push_frames(err_frame, broadcast_spectators=False)
                    continue

                async with self._lock:
                    raw_thought = msg.get("thought")
                    clean_thought = (
                        raw_thought.strip()[:500]
                        if isinstance(raw_thought, str) and raw_thought.strip()
                        else None
                    )
                    ok, frames = self.game.apply_action(
                        seat_id=seat_id,
                        frame_id=msg.get("frame_id"),
                        action=msg.get("action"),
                        params=msg.get("params", {}),
                    )
                    if ok:
                        thought_tag = " [含思考]" if clean_thought else ""
                        logger.info(
                            "动作生效 [%s]: %s %s%s",
                            seat_id,
                            msg.get("action"),
                            msg.get("params", {}),
                            thought_tag,
                        )
                        observed = {
                            "from": seat_id,
                            "action": msg.get("action"),
                            "params": msg.get("params", {}),
                        }
                        if clean_thought:
                            observed["thought"] = clean_thought
                        await self._push_frames(
                            frames,
                            broadcast_spectators=True,
                            observed_action=observed,
                        )
                    else:
                        logger.warning(
                            "动作拦截 [%s]: %s -> %s",
                            seat_id,
                            msg.get("action"),
                            frames[seat_id]["last_action"]["msg"],
                        )
                        await self._push_frames(frames, broadcast_spectators=False)

        except websockets.ConnectionClosed:
            logger.info("连接断开: %s", "旁观者" if is_spectator else (seat_id or "未入座客户端"))
        finally:
            if is_spectator:
                async with self._lock:
                    self._spectators.pop(ws, None)
            elif seat_id is not None:
                stale_players: list[ServerConnection] = []
                spec_notice: list[ServerConnection] = []
                async with self._lock:
                    if self._connections.get(seat_id) is ws:
                        del self._connections[seat_id]
                        game_status = getattr(self.game, "status", None)
                        should_reset = False
                        if self._game_factory is not None:
                            if self._is_v02:
                                # Preserve active v0.2 matches so players can reconnect with seat_token
                                should_reset = not self._connections and game_status == "finished"
                            else:
                                should_reset = not self._connections or game_status in ("playing", "finished")
                        if should_reset and self._game_factory is not None:
                            stale_players = list(self._connections.values())
                            spec_notice = list(self._spectators.keys())
                            self.game = self._game_factory()
                            self.protocol_version = (
                                self._protocol_override
                                if self._protocol_override is not None
                                else str(getattr(self.game, "protocol_version", PROTOCOL_VERSION))
                            )
                            self._is_v02 = self.protocol_version == "0.2"
                            self._connections.clear()
                            self._token_to_seat.clear()
                            self._seat_to_token.clear()
                            self._action_acks.clear()
                            self._last_player_frames.clear()
                            self._last_spectator_frame = None
                            self._last_spectator_frames.clear()
                            logger.info(
                                "玩家 %s 断开连接，房间已自动重置（通知剩余玩家 %d 人）。",
                                seat_id,
                                len(stale_players),
                            )
                for p_ws in stale_players:
                    err = (
                        {"type": "error", "error": "room_reset", "detail": f"Opponent ({seat_id}) disconnected; room reset."}
                        if self._is_v02
                        else {"type": "error", "msg": f"对手（{seat_id}）已断开连接，房间已自动重置，请重新连接开始新局。"}
                    )
                    await self._send_json(p_ws, err)
                    try:
                        await p_ws.close()
                    except Exception:
                        pass
                for s_ws in spec_notice:
                    err = (
                        {"type": "error", "error": "room_reset", "detail": f"Player ({seat_id}) disconnected; room reset."}
                        if self._is_v02
                        else {"type": "error", "msg": f"玩家（{seat_id}）已断开连接，房间已自动重置，等待新对局开始。"}
                    )
                    await self._send_json(s_ws, err)


def build_server(
    host: str,
    port: int,
    game_name: str,
    initial_dice: int,
    goal: int,
    *,
    seed: int | None = None,
    elite_url: str = "ws://127.0.0.1:3000",
    lobby_name: str = "GameJack Table",
    lobby_id: str | None = None,
    chips: int = 1000,
    sb: int = 10,
    bb: int = 20,
    players: int = 6,
    match_hands: int = 0,
    spectator_token: str | None = None,
    allow_omniscient: bool = False,
    error_recovery: str | None = None,
) -> Any:
    spec_tokens = {spectator_token: "omniscient"} if spectator_token else None
    allowed_views = {"public", "omniscient"} if (allow_omniscient or spectator_token) else {"public"}
    if game_name == "elite_poker":
        return ElitePokerGameJackServer(
            host=host,
            port=port,
            elite_ws_url=elite_url,
            lobby_name=lobby_name,
            lobby_id=lobby_id,
            starting_chips=chips,
            small_blind=sb,
            big_blind=bb,
            max_players=players,
            match_hands=match_hands,
            allow_omniscient=allow_omniscient,
            spectator_tokens=spec_tokens,
        )
    elif game_name == "2048":
        factory: Callable[[], Any] = lambda: Game2048Adapter(goal=goal)
        return GameJackServer(
            host=host,
            port=port,
            game_factory=factory,
            allowed_spectator_views=allowed_views,
            spectator_tokens=spec_tokens,
            error_recovery=error_recovery,
        )
    elif game_name == "liars_dice":
        factory = lambda: LiarsDiceGame(initial_dice=initial_dice)
        return GameJackServer(
            host=host,
            port=port,
            game_factory=factory,
            allowed_spectator_views=allowed_views,
            spectator_tokens=spec_tokens,
            error_recovery=error_recovery,
        )
    elif game_name == "wumpus":
        factory = lambda: WumpusDungeonGame(seed=seed)
        return GameJackServer(
            host=host,
            port=port,
            game_factory=factory,
            protocol_version="0.2",
            allowed_spectator_views=allowed_views,
            spectator_tokens=spec_tokens,
            error_recovery=error_recovery,
        )
    elif game_name == "splendor":
        if SplendorGameAdapter is None:
            raise RuntimeError("splendor_adapter 无法加载，请先克隆 Srivar-Burla/splendor 到 third_party/splendor。")
        num_p = min(4, max(2, players))
        factory = lambda: SplendorGameAdapter(num_players=num_p, seed=seed)
        return GameJackServer(
            host=host,
            port=port,
            game_factory=factory,
            protocol_version="0.2",
            allowed_spectator_views=allowed_views,
            spectator_tokens=spec_tokens,
            error_recovery=error_recovery,
        )
    else:
        raise ValueError(f"不支持的游戏: {game_name}")


async def _run_cli(
    host: str,
    port: int,
    game_name: str,
    initial_dice: int,
    goal: int,
    *,
    seed: int | None = None,
    elite_url: str = "ws://127.0.0.1:3000",
    lobby_name: str = "GameJack Table",
    lobby_id: str | None = None,
    chips: int = 1000,
    sb: int = 10,
    bb: int = 20,
    players: int = 6,
    match_hands: int = 0,
    spectator_token: str | None = None,
    allow_omniscient: bool = False,
    error_recovery: str | None = None,
) -> None:
    server: Any = build_server(
        host,
        port,
        game_name,
        initial_dice,
        goal,
        seed=seed,
        elite_url=elite_url,
        lobby_name=lobby_name,
        lobby_id=lobby_id,
        chips=chips,
        sb=sb,
        bb=bb,
        players=players,
        match_hands=match_hands,
        spectator_token=spectator_token,
        allow_omniscient=allow_omniscient,
        error_recovery=error_recovery,
    )

    await server.start()
    try:
        await asyncio.Future()  # Run forever until Ctrl+C
    except asyncio.CancelledError:
        pass
    finally:
        await server.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack WebSocket Server (v0.1–v0.4)")
    parser.add_argument(
        "--game",
        choices=["2048", "liars_dice", "elite_poker", "wumpus", "splendor"],
        default="2048",
        help="Game adapter to host (default: 2048)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--dice", type=int, default=INITIAL_DICE, help="Initial dice for liars_dice (default: 5)")
    parser.add_argument("--goal", type=int, default=2048, help="Target tile for 2048 (default: 2048)")
    parser.add_argument("--seed", type=int, default=None, help="Optional RNG seed for wumpus dungeon")
    parser.add_argument(
        "--spectator-token",
        default=None,
        help="Enable omniscient spectator view guarded by this secret token",
    )
    parser.add_argument(
        "--allow-omniscient-spectator",
        action="store_true",
        help="Explicitly allow unauthenticated omniscient spectator view (local debug only)",
    )
    parser.add_argument(
        "--error-recovery",
        choices=["off", "legal_list", "stop", "silent"],
        default="off",
        help="v0.4 error_recovery capability advertised in joined handshake",
    )
    # Elite-Poker bridge options
    parser.add_argument("--elite-url", default="ws://127.0.0.1:3000", help="Upstream Elite-Poker WS URL")
    parser.add_argument("--lobby-name", default="GameJack Table", help="Elite-Poker lobby name to create/join")
    parser.add_argument("--lobby-id", default=None, help="Specific Elite-Poker lobby ID to join (optional)")
    parser.add_argument("--chips", type=int, default=1000, help="Starting chips for elite_poker (default: 1000)")
    parser.add_argument("--sb", type=int, default=10, help="Small blind for elite_poker (default: 10)")
    parser.add_argument("--bb", type=int, default=20, help="Big blind for elite_poker (default: 20)")
    parser.add_argument("--players", type=int, default=6, help="Max seats for elite_poker (default: 6)")
    parser.add_argument("--match-hands", type=int, default=0, help="Finish after N hands (0 = tournament win)")
    args = parser.parse_args()
    try:
        asyncio.run(
            _run_cli(
                args.host,
                args.port,
                args.game,
                args.dice,
                args.goal,
                seed=args.seed,
                elite_url=args.elite_url,
                lobby_name=args.lobby_name,
                lobby_id=args.lobby_id,
                chips=args.chips,
                sb=args.sb,
                bb=args.bb,
                players=args.players,
                match_hands=args.match_hands,
                spectator_token=args.spectator_token,
                allow_omniscient=args.allow_omniscient_spectator,
                error_recovery=None if args.error_recovery == "off" else args.error_recovery,
            )
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
