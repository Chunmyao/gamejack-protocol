"""GameJack v0.1 — Unified WebSocket Game Server.

Hosts a 2-player Liar's Dice room on a single WebSocket port (default
ws://127.0.0.1:8765) so AI agents and accessibility voice shells connect
to the exact same endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import secrets
from pathlib import Path
from typing import Any, Callable

import websockets
from websockets.asyncio.server import Server, ServerConnection
from websockets.datastructures import Headers
from websockets.http11 import Response

from game_2048_adapter import Game2048Adapter
from game_core import INITIAL_DICE, PROTOCOL_VERSION, LiarsDiceGame

WEB_CONSOLE_PATH = Path(__file__).with_name("web_console.html")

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
    ) -> None:
        self.host = host
        self.port = port
        self._game_factory = game_factory
        self.game: Any = game or (
            game_factory() if game_factory is not None else LiarsDiceGame(initial_dice=initial_dice)
        )
        self._lock = asyncio.Lock()
        self._ws_server: Server | None = None
        self._connections: dict[str, ServerConnection] = {}  # seat_id -> ws
        self._token_to_seat: dict[str, str] = {}  # seat_token -> seat_id
        self._seat_to_token: dict[str, str] = {}  # seat_id -> seat_token
        self._spectators: set[ServerConnection] = set()
        self._last_spectator_frame: dict[str, Any] | None = None

    async def _process_request(self, _connection: ServerConnection, request: Any) -> Response | None:
        """Serve web_console.html on plain HTTP requests to the same port."""
        if request.headers.get("Upgrade", "").lower() == "websocket":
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
            "GameJack v0.1 已启动 | 网页控制台: http://%s:%d/ | WebSocket: ws://%s:%d",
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

        world = rep_frame.get("world") or {}
        if world.get("game") == "2048":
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
            "protocol": rep_frame.get("protocol", PROTOCOL_VERSION),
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
        # Spectator-only God View for hidden-hand games (e.g. Liar's Dice)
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
            spec_frame["observed_action"] = observed_action
        return spec_frame

    async def _push_frames(
        self,
        frames: dict[str, dict[str, Any]],
        *,
        broadcast_spectators: bool = True,
        observed_action: dict[str, Any] | None = None,
    ) -> None:
        tasks = []
        for seat_id, frame in frames.items():
            ws = self._connections.get(seat_id)
            if ws is not None:
                tasks.append(self._send_json(ws, frame))

        if broadcast_spectators:
            spec_frame = self._build_spectator_frame(frames, observed_action=observed_action)
            if spec_frame is not None:
                self._last_spectator_frame = spec_frame
                for spec_ws in list(self._spectators):
                    tasks.append(self._send_json(spec_ws, spec_frame))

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
                await self._send_json(
                    ws, {"type": "error", "msg": "握手消息必须是合法 JSON。"}
                )
                return

            if not isinstance(join_msg, dict) or join_msg.get("type") not in ("join", "spectate"):
                await self._send_json(
                    ws, {"type": "error", "msg": "首条消息必须是 type='join' 或 type='spectate'。"}
                )
                return

            player_name = str(join_msg.get("name", "")).strip() or "Anonymous"

            if join_msg.get("type") == "spectate":
                is_spectator = True
                async with self._lock:
                    self._spectators.add(ws)
                    await self._send_json(
                        ws,
                        {
                            "type": "spectating",
                            "protocol": PROTOCOL_VERSION,
                            "role": "spectator",
                        },
                    )
                    logger.info("旁观者加入: %s (当前旁观 %d 人)", player_name, len(self._spectators))
                    if self._last_spectator_frame is not None:
                        await self._send_json(ws, self._last_spectator_frame)

                # Spectators are strictly read-only
                async for _raw_msg in ws:
                    await self._send_json(
                        ws,
                        {"type": "error", "msg": "旁观模式仅支持只读观看，不能提交动作。"},
                    )
                return

            async with self._lock:
                if self.game.is_full:
                    await self._send_json(
                        ws, {"type": "error", "msg": "房间已满。"}
                    )
                    return

                seat_id = self.game.add_player(player_name)
                seat_token = f"tok_{secrets.token_urlsafe(16)}"
                self._connections[seat_id] = ws
                self._token_to_seat[seat_token] = seat_id
                self._seat_to_token[seat_id] = seat_token

                await self._send_json(
                    ws,
                    {
                        "type": "joined",
                        "seat_token": seat_token,
                        "seat_id": seat_id,
                        "protocol": PROTOCOL_VERSION,
                    },
                )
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
                    async with self._lock:
                        err_frame = self.game._reject(seat_id, "消息不是合法的 JSON 格式。")
                        await self._push_frames(err_frame, broadcast_spectators=False)
                    continue

                if not isinstance(msg, dict) or msg.get("type") != "semantic_action":
                    async with self._lock:
                        err_frame = self.game._reject(
                            seat_id, "仅支持 type='semantic_action' 消息。"
                        )
                        await self._push_frames(err_frame, broadcast_spectators=False)
                    continue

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
                        observed: dict[str, Any] = {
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
                    self._spectators.discard(ws)
            elif seat_id is not None:
                stale_players: list[ServerConnection] = []
                spec_notice: list[ServerConnection] = []
                async with self._lock:
                    if self._connections.get(seat_id) is ws:
                        del self._connections[seat_id]
                        if self._game_factory is not None and (
                            not self._connections
                            or getattr(self.game, "status", None) in ("playing", "finished")
                        ):
                            stale_players = list(self._connections.values())
                            spec_notice = list(self._spectators)
                            self.game = self._game_factory()
                            self._connections.clear()
                            self._token_to_seat.clear()
                            self._seat_to_token.clear()
                            self._last_spectator_frame = None
                            logger.info(
                                "玩家 %s 断开连接，房间已自动重置（通知剩余玩家 %d 人）。",
                                seat_id,
                                len(stale_players),
                            )
                for p_ws in stale_players:
                    await self._send_json(
                        p_ws,
                        {
                            "type": "error",
                            "msg": f"对手（{seat_id}）已断开连接，房间已自动重置，请重新连接开始新局。",
                        },
                    )
                    try:
                        await p_ws.close()
                    except Exception:
                        pass
                for s_ws in spec_notice:
                    await self._send_json(
                        s_ws,
                        {
                            "type": "error",
                            "msg": f"玩家（{seat_id}）已断开连接，房间已自动重置，等待新对局开始。",
                        },
                    )


async def _run_cli(host: str, port: int, game_name: str, initial_dice: int, goal: int) -> None:
    if game_name == "2048":
        factory: Callable[[], Any] = lambda: Game2048Adapter(goal=goal)
    elif game_name == "liars_dice":
        factory = lambda: LiarsDiceGame(initial_dice=initial_dice)
    else:
        raise ValueError(f"不支持的游戏: {game_name}")

    server = GameJackServer(host=host, port=port, game_factory=factory)
    await server.start()
    try:
        await asyncio.Future()  # Run forever until Ctrl+C
    except asyncio.CancelledError:
        pass
    finally:
        await server.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack v0.1 WebSocket Server")
    parser.add_argument(
        "--game",
        choices=["2048", "liars_dice"],
        default="2048",
        help="Game adapter to host (default: 2048)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--dice", type=int, default=INITIAL_DICE, help="Initial dice for liars_dice (default: 5)")
    parser.add_argument("--goal", type=int, default=2048, help="Target tile for 2048 (default: 2048)")
    args = parser.parse_args()
    try:
        asyncio.run(_run_cli(args.host, args.port, args.game, args.dice, args.goal))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
