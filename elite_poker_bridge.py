"""GameJack v0.1 — Bridge Server for the open-source `opadips/Elite-Poker` game.

Connects GameJack clients (ai_driver.py, a11y_shell.py, mcp_bridge.py, web_console.html)
to a live Node.js Elite-Poker server (ws://127.0.0.1:3000) WITHOUT modifying
Elite-Poker's rules/GUI or any universal GameJack client.

Strict guarantees (all 4 GameJack v0.1 redlines + one-way glass):
1. Per-seat view isolation: even though Elite-Poker broadcasts raw `holeCards` in its
   internal `gameState`, each GameJack player's `semantic_frame` is built from an explicit
   allowlist so opponent hole cards NEVER appear in any player's JSON.
2. Dynamic self-describing `available_actions`: non-active seats, spectators, paused
   tables, and finished matches always receive `[]`. Raise bounds are validated BEFORE
   forwarding to Elite-Poker (since Elite-Poker silently ignores invalid raises).
3. Explicit trust tagging: Dealer / system messages use `trust="system"`; non-Dealer
   player chat uses `trust="player_speech"` with `from`.
4. ARIA-inspired urgency tiers: `"interrupt"`, `"normal"`, `"background"`.
5. One-way glass: optional `thought` on `semantic_action` is pushed ONLY to GameJack
   spectators (`observed_action.thought`) and NEVER forwarded to Elite-Poker or opponents.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import Server, ServerConnection
from websockets.datastructures import Headers
from websockets.http11 import Response

from game_core import PROTOCOL_VERSION

WEB_CONSOLE_PATH = Path(__file__).with_name("web_console.html")
MAX_SPEECH_LEN = 200
MAX_EP_NAME_LEN = 15

logger = logging.getLogger("gamejack.elite_poker")

ROUND_LABELS = {
    "preflop": "翻牌前",
    "flop": "翻牌",
    "turn": "转牌",
    "river": "河牌",
    "showdown": "摊牌",
}


def format_card(card: Any) -> str:
    """Format an Elite-Poker card object ({rank, suit}) into a compact string like 'A♠'."""
    if isinstance(card, str):
        return card
    if isinstance(card, dict):
        rank = str(card.get("rank", "?"))
        suit = str(card.get("suit", ""))
        return f"{rank}{suit}"
    return str(card)


def format_cards(cards: Any) -> list[str]:
    if not isinstance(cards, list):
        return []
    return [format_card(c) for c in cards]


def sanitize_ep_name(raw_name: str, existing_names: set[str], fallback: str) -> str:
    """Make a player name valid for Elite-Poker (1..15 chars, case-insensitively unique)."""
    cleaned = " ".join((raw_name or fallback).strip().split())
    if not cleaned:
        cleaned = fallback
    base = cleaned[:MAX_EP_NAME_LEN]
    lower_existing = {n.lower() for n in existing_names}
    if base.lower() not in lower_existing:
        return base
    for idx in range(2, 100):
        suffix = f"_{idx}"
        candidate = f"{base[: MAX_EP_NAME_LEN - len(suffix)]}{suffix}"
        if candidate.lower() not in lower_existing:
            return candidate
    return f"P{secrets.token_hex(3)}"[:MAX_EP_NAME_LEN]


def _find_player(state: dict[str, Any], ep_player_id: str | None) -> dict[str, Any] | None:
    if not ep_player_id:
        return None
    for p in state.get("players") or []:
        if isinstance(p, dict) and p.get("id") == ep_player_id:
            return p
    return None


def _seat_label_for_ep_id(
    ep_id: str | None,
    ep_to_seat: dict[str, str] | None,
) -> str | None:
    if not ep_id:
        return None
    if ep_to_seat and ep_id in ep_to_seat:
        return ep_to_seat[ep_id]
    return ep_id


def _opponent_public_view(
    player: dict[str, Any],
    *,
    dealer_ep_id: str | None,
    ep_to_seat: dict[str, str] | None,
) -> dict[str, Any]:
    """Allowlist-only public view of another player. NEVER includes holeCards/cards/private."""
    pid = str(player.get("id", ""))
    last_act = player.get("lastAction")
    clean_last_act: dict[str, Any] | None = None
    if isinstance(last_act, dict) and last_act.get("type"):
        clean_last_act = {
            "type": str(last_act.get("type", "")),
            "amount": int(last_act.get("amount") or 0),
        }
    return {
        "id": _seat_label_for_ep_id(pid, ep_to_seat) or pid,
        "name": str(player.get("name", pid)),
        "chips": int(player.get("chips") or 0),
        "current_bet": int(player.get("currentBet") or 0),
        "folded": bool(player.get("folded", False)),
        "is_all_in": bool(player.get("isAllIn", False)),
        "is_spectator": bool(player.get("isSpectator", False)),
        "is_dealer": bool(dealer_ep_id and pid == dealer_ep_id),
        "last_action": clean_last_act,
        "score": int(player.get("score") or 0),
    }


def compute_available_actions(
    state: dict[str, Any],
    ep_player_id: str | None,
    *,
    status: str,
    big_blind: int,
    min_raise: int,
) -> list[dict[str, Any]]:
    """Compute the strictly legal GameJack `available_actions` schema for `ep_player_id`."""
    if status != "playing":
        return []
    if not state.get("handInProgress") or not state.get("waitingForAction") or state.get("paused"):
        return []
    if not ep_player_id or state.get("currentPlayerId") != ep_player_id:
        return []

    me = _find_player(state, ep_player_id)
    if me is None or me.get("folded") or me.get("isAllIn") or me.get("isSpectator"):
        return []

    chips = int(me.get("chips") or 0)
    my_bet = int(me.get("currentBet") or 0)
    cur_bet = int(state.get("currentBet") or 0)
    to_call = max(0, cur_bet - my_bet)
    min_inc = max(int(big_blind), int(min_raise))

    actions: list[dict[str, Any]] = []
    if to_call == 0:
        actions.append(
            {
                "action": "check",
                "label": "过牌 (Check)",
                "desc": "无需跟注，免费看牌并轮到下一位玩家",
                "params": {},
            }
        )
    else:
        call_amt = min(to_call, chips)
        actions.append(
            {
                "action": "call",
                "label": f"跟注 {call_amt} (Call)",
                "desc": f"补齐 {call_amt} 筹码跟注当前下注 {cur_bet}",
                "params": {},
            }
        )
        actions.append(
            {
                "action": "fold",
                "label": "弃牌 (Fold)",
                "desc": "放弃本手底牌与已投入筹码",
                "params": {},
            }
        )

    max_inc = chips - to_call
    if chips > to_call and max_inc >= min_inc:
        verb = "下注" if cur_bet == 0 else "加注"
        actions.append(
            {
                "action": "raise",
                "label": f"{verb} (Raise)",
                "desc": (
                    f"在跟注 {to_call} 基础上额外加注 {min_inc}~{max_inc} 筹码"
                    f"（本轮总下注将变为 {cur_bet + min_inc}~{cur_bet + max_inc}），可附带一句发言"
                ),
                "params": {
                    "amount": {"type": "int", "min": min_inc, "max": max_inc},
                    "speech": {"type": "string", "optional": True},
                },
            }
        )

    if chips > 0:
        actions.append(
            {
                "action": "allin",
                "label": f"全下 {chips} (All-in)",
                "desc": f"投入剩余全部 {chips} 筹码",
                "params": {},
            }
        )

    actions.append(
        {
            "action": "resign",
            "label": "主动认输 (Resign)",
            "desc": "立刻投降认输并结束整局比赛，直接判定对手获胜（可附带一句认输发言）",
            "params": {
                "speech": {"type": "string", "optional": True},
            },
        }
    )

    return actions


def _build_player_summary(
    seat_id: str,
    me: dict[str, Any] | None,
    state: dict[str, Any],
    *,
    status: str,
    winner: str | None,
    hand_num: int,
    active_seat: str | None,
    community_cards: list[str],
    opponents: list[dict[str, Any]],
) -> str:
    round_key = str(state.get("currentRound") or "preflop")
    round_cn = ROUND_LABELS.get(round_key, round_key)
    pot = int(state.get("totalPot") or 0)
    cur_bet = int(state.get("currentBet") or 0)
    board_str = " ".join(community_cards) if community_cards else "无"

    if status == "waiting":
        return f"等待开局 | 座位: {seat_id} | 在座玩家: {len(opponents) + (1 if me else 0)} 人"
    if status == "finished":
        res = "你获胜了！" if winner == seat_id else (f"胜者: {winner}" if winner else "本局结束")
        chips = int(me.get("chips") or 0) if me else 0
        return f"德州扑克结束 | {res} | 你的筹码: {chips} | 总手数: {hand_num}"

    my_cards = " ".join(format_cards(me.get("holeCards"))) if me else "无"
    my_chips = int(me.get("chips") or 0) if me else 0
    opp_str = (
        ", ".join(
            f"{o['name']}({o['chips']}筹码"
            + (",已弃牌" if o["folded"] else (",全下" if o["is_all_in"] else ""))
            + ")"
            for o in opponents
            if not o["is_spectator"]
        )
        or "等待加入"
    )
    turn_str = (
        "轮到你操作"
        if active_seat == seat_id and state.get("handInProgress") and state.get("waitingForAction")
        else ("结算/发牌中" if not state.get("handInProgress") else "等待对手操作")
    )
    return (
        f"德州扑克 第 {max(1, hand_num)} 手 [{round_cn}] | "
        f"底池: {pot} 当前注: {cur_bet} | 公共牌: [{board_str}] | "
        f"你的底牌: [{my_cards}] 筹码: {my_chips} | 对手: {opp_str} | {turn_str}"
    )


def build_player_frame(
    seat_id: str,
    ep_player_id: str | None,
    state: dict[str, Any],
    frame_id: int,
    *,
    status: str,
    winner: str | None,
    hand_num: int,
    big_blind: int,
    min_raise: int,
    events: list[dict[str, Any]],
    last_action: dict[str, Any],
    ep_to_seat: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a strictly view-isolated GameJack `semantic_frame` for a seated player.

    Pure function: changing any other player's `holeCards` leaves the returned dict
    byte-for-byte identical.
    """
    players = [p for p in (state.get("players") or []) if isinstance(p, dict)]
    me = _find_player(state, ep_player_id)
    dealer_ep_id = str(state.get("dealerIndex")) if state.get("dealerIndex") else None
    dealer_player = _find_player(state, dealer_ep_id)
    active_ep_id = str(state.get("currentPlayerId")) if state.get("currentPlayerId") else None
    active_player = _find_player(state, active_ep_id)
    active_seat = _seat_label_for_ep_id(active_ep_id, ep_to_seat)

    community_cards = format_cards(state.get("communityCards"))
    my_cards = format_cards(me.get("holeCards")) if me else []

    opponents = [
        _opponent_public_view(p, dealer_ep_id=dealer_ep_id, ep_to_seat=ep_to_seat)
        for p in players
        if p.get("id") != ep_player_id
    ]

    available_actions = compute_available_actions(
        state,
        ep_player_id,
        status=status,
        big_blind=big_blind,
        min_raise=min_raise,
    )

    self_public: dict[str, Any] = (
        {
            "name": str(me.get("name", seat_id)),
            "chips": int(me.get("chips") or 0),
            "current_bet": int(me.get("currentBet") or 0),
            "folded": bool(me.get("folded", False)),
            "is_all_in": bool(me.get("isAllIn", False)),
            "is_spectator": bool(me.get("isSpectator", False)),
            "is_dealer": bool(dealer_ep_id and me.get("id") == dealer_ep_id),
            "ready": bool(me.get("ready", False)),
            "score": int(me.get("score") or 0),
        }
        if me is not None
        else {"name": seat_id, "chips": 0, "is_spectator": True}
    )

    summary = _build_player_summary(
        seat_id,
        me,
        state,
        status=status,
        winner=winner,
        hand_num=hand_num,
        active_seat=active_seat,
        community_cards=community_cards,
        opponents=opponents,
    )

    if status == "finished":
        turn_phase = "finished"
    elif status == "waiting":
        turn_phase = "waiting_for_players"
    elif available_actions:
        turn_phase = "your_turn"
    elif not state.get("handInProgress"):
        turn_phase = "settling"
    else:
        turn_phase = "waiting_for_opponent"

    return {
        "type": "semantic_frame",
        "protocol": PROTOCOL_VERSION,
        "frame_id": frame_id,
        "summary_text": summary,
        "self": {
            "id": seat_id,
            "private": {"hole_cards": my_cards},
            "public": self_public,
        },
        "world": {
            "game": "elite_poker",
            "status": status,
            "turn_phase": turn_phase,
            "hand": hand_num,
            "round": str(state.get("currentRound") or "preflop"),
            "active_seat": active_seat if state.get("handInProgress") else None,
            "active_player_name": (
                str(active_player.get("name"))
                if active_player and state.get("handInProgress")
                else None
            ),
            "winner": winner,
            "pot": int(state.get("totalPot") or 0),
            "current_bet": int(state.get("currentBet") or 0),
            "big_blind": int(big_blind),
            "min_raise": int(min_raise),
            "community_cards": community_cards,
            "hand_in_progress": bool(state.get("handInProgress", False)),
            "dealer_name": str(dealer_player.get("name")) if dealer_player else None,
            "opponents": opponents,
        },
        "last_action": last_action,
        "events": events,
        "available_actions": available_actions,
    }


def build_spectator_frame(
    state: dict[str, Any],
    *,
    frame_id: int,
    status: str,
    winner: str | None,
    hand_num: int,
    big_blind: int,
    min_raise: int,
    active_available_actions: list[dict[str, Any]],
    events: list[dict[str, Any]],
    last_action: dict[str, Any],
    observed_action: dict[str, Any] | None = None,
    ep_to_seat: dict[str, str] | None = None,
    spectator_view: str = "public",
) -> dict[str, Any]:
    """Build a read-only spectator frame (public by default; omniscient only when authorized)."""
    players = [p for p in (state.get("players") or []) if isinstance(p, dict)]
    dealer_ep_id = str(state.get("dealerIndex")) if state.get("dealerIndex") else None
    dealer_player = _find_player(state, dealer_ep_id)
    active_ep_id = str(state.get("currentPlayerId")) if state.get("currentPlayerId") else None
    active_player = _find_player(state, active_ep_id)
    active_seat = _seat_label_for_ep_id(active_ep_id, ep_to_seat)
    community_cards = format_cards(state.get("communityCards"))
    round_key = str(state.get("currentRound") or "preflop")
    round_cn = ROUND_LABELS.get(round_key, round_key)
    pot = int(state.get("totalPot") or 0)

    public_opponents = [
        _opponent_public_view(p, dealer_ep_id=dealer_ep_id, ep_to_seat=ep_to_seat)
        for p in players
    ]
    god_players = []
    for p in players:
        pid = str(p.get("id", ""))
        god_players.append(
            {
                "id": _seat_label_for_ep_id(pid, ep_to_seat) or pid,
                "name": str(p.get("name", pid)),
                "chips": int(p.get("chips") or 0),
                "current_bet": int(p.get("currentBet") or 0),
                "folded": bool(p.get("folded", False)),
                "is_all_in": bool(p.get("isAllIn", False)),
                "is_spectator": bool(p.get("isSpectator", False)),
                "is_dealer": bool(dealer_ep_id and pid == dealer_ep_id),
                "hole_cards": format_cards(p.get("holeCards")),
                "score": int(p.get("score") or 0),
            }
        )

    parts = [f"旁观视图 · 德州扑克 第 {max(1, hand_num)} 手 [{round_cn}]", f"底池: {pot}"]
    if community_cards:
        parts.append(f"公共牌: [{' '.join(community_cards)}]")
    if status == "finished":
        parts.append(f"已结束（胜者: {winner}）" if winner else "已结束")
    elif active_player and state.get("handInProgress"):
        parts.append(f"当前行动: {active_player.get('name')}")
    parts.append(f"在场人数: {len(players)}")

    if status == "finished":
        spec_turn_phase = "finished"
    elif status == "waiting":
        spec_turn_phase = "waiting_for_players"
    elif not state.get("handInProgress"):
        spec_turn_phase = "settling"
    else:
        spec_turn_phase = "waiting_for_opponent"

    spec_frame: dict[str, Any] = {
        "type": "semantic_frame",
        "protocol": PROTOCOL_VERSION,
        "frame_id": frame_id,
        "spectator": True,
        "summary_text": " | ".join(parts),
        "self": {"id": "spectator", "private": {}, "public": {}},
        "world": {
            "game": "elite_poker",
            "status": status,
            "turn_phase": spec_turn_phase,
            "hand": hand_num,
            "round": round_key,
            "active_seat": active_seat if state.get("handInProgress") else None,
            "active_player_name": (
                str(active_player.get("name"))
                if active_player and state.get("handInProgress")
                else None
            ),
            "winner": winner,
            "pot": pot,
            "current_bet": int(state.get("currentBet") or 0),
            "big_blind": int(big_blind),
            "min_raise": int(min_raise),
            "community_cards": community_cards,
            "hand_in_progress": bool(state.get("handInProgress", False)),
            "dealer_name": str(dealer_player.get("name")) if dealer_player else None,
            "opponents": public_opponents,
        },
        "last_action": last_action,
        "events": events,
        "available_actions": [],
    }
    if spectator_view == "omniscient":
        spec_frame["active_available_actions"] = active_available_actions
        spec_frame["god_view"] = {
            "game": "elite_poker",
            "pot": pot,
            "round": round_key,
            "community_cards": community_cards,
            "players": god_players,
        }
        if observed_action is not None:
            spec_frame["observed_action"] = observed_action
    return spec_frame


@dataclass
class _SeatSession:
    seat_id: str
    seat_token: str
    name: str
    ep_name: str
    gj_ws: ServerConnection
    ep_ws: ClientConnection | None = None
    ep_player_id: str | None = None
    upstream_task: asyncio.Task[None] | None = None
    joined_lobby: bool = False
    joining_lobby: bool = False
    creating_lobby_sent: bool = False
    sat_in: bool = False
    sent_ready: bool = False
    frame_id: int = 0
    last_dedup_key: str | None = None
    awaiting_action_state_sig: str | None = None
    pending_events: list[dict[str, Any]] = field(default_factory=list)


class ElitePokerGameJackServer:
    """GameJack v0.1 WebSocket + HTTP server backed by a live `opadips/Elite-Poker` server."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8765,
        elite_ws_url: str = "ws://127.0.0.1:3000",
        lobby_name: str = "GameJack Table",
        lobby_id: str | None = None,
        starting_chips: int = 1000,
        small_blind: int = 10,
        big_blind: int = 20,
        max_players: int = 6,
        match_hands: int = 0,
        allow_omniscient: bool = False,
        spectator_tokens: dict[str, str] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.elite_ws_url = elite_ws_url
        self.lobby_name = (lobby_name or "GameJack Table").strip()[:32]
        self.configured_lobby_id = lobby_id.strip() if lobby_id else None
        self.starting_chips = max(100, int(starting_chips))
        self.small_blind = max(1, int(small_blind))
        self.big_blind = max(self.small_blind, int(big_blind))
        self.max_players = max(2, min(10, int(max_players)))
        self.match_hands = max(0, int(match_hands))
        self.allow_omniscient = bool(allow_omniscient)
        self.spectator_tokens: dict[str, str] = dict(spectator_tokens) if spectator_tokens else {}

        self._lock = asyncio.Lock()
        self._ws_server: Server | None = None
        self._seats: dict[str, _SeatSession] = {}
        self._token_to_seat: dict[str, str] = {}
        self._ep_to_seat: dict[str, str] = {}
        self._spectators: dict[ServerConnection, str] = {}
        self._last_spectator_frame: dict[str, Any] | None = None
        self._last_spectator_frames: dict[str, dict[str, Any]] = {}
        self._spectator_frame_id: int = 0

        # Shared upstream lobby/match tracking
        self._active_lobby_id: str | None = self.configured_lobby_id
        self._creating_lobby: bool = False
        self._creating_lobby_owner: str | None = None
        self._lobby_event = asyncio.Event()
        if self._active_lobby_id:
            self._lobby_event.set()
        self._latest_state: dict[str, Any] | None = None
        self._status: str = "waiting"  # waiting | playing | finished
        self._winner: str | None = None
        self._hand_num: int = 0
        self._completed_hands: int = 0
        self._min_raise: int = self.big_blind
        self._prev_hand_in_progress: bool = False
        self._prev_round: str | None = None
        self._prev_current_bet: int = 0
        self._prev_winner_ts: Any = None
        self._prev_scores: dict[str, int] = {}

    @property
    def bound_port(self) -> int:
        if self._ws_server is None or not self._ws_server.sockets:
            return self.port
        return self._ws_server.sockets[0].getsockname()[1]

    async def _process_request(self, _connection: ServerConnection, request: Any) -> Response | None:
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
        if path in ("/", "/index.html") and WEB_CONSOLE_PATH.is_file():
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

    async def start(self) -> None:
        self._ws_server = await websockets.serve(
            self._handle_client,
            self.host,
            self.port,
            process_request=self._process_request,
        )
        logger.info(
            "GameJack Elite-Poker 桥接已启动 | 网页控制台: http://%s:%d/ | WS: ws://%s:%d -> 上游 %s (房间: %s)",
            self.host,
            self.bound_port,
            self.host,
            self.bound_port,
            self.elite_ws_url,
            self._active_lobby_id or self.lobby_name,
        )

    async def stop(self) -> None:
        async with self._lock:
            seats = list(self._seats.values())
            self._seats.clear()
            self._token_to_seat.clear()
            self._ep_to_seat.clear()
        for seat in seats:
            await self._close_upstream(seat)
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
            self._ws_server = None
            logger.info("GameJack Elite-Poker 桥接已关闭。")

    async def _close_upstream(self, seat: _SeatSession) -> None:
        if seat.upstream_task is not None and not seat.upstream_task.done():
            seat.upstream_task.cancel()
            try:
                await seat.upstream_task
            except (asyncio.CancelledError, Exception):
                pass
            seat.upstream_task = None
        if seat.ep_ws is not None:
            try:
                await seat.ep_ws.close()
            except Exception:
                pass
            seat.ep_ws = None

    async def _send_json(self, ws: ServerConnection | ClientConnection, payload: dict[str, Any]) -> None:
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
        except websockets.ConnectionClosed:
            pass

    def _allocate_seat_id(self) -> str:
        for idx in range(1, self.max_players + 1):
            sid = f"player_{idx}"
            if sid not in self._seats:
                return sid
        raise ValueError("房间已满")

    def _reset_match_state_locked(self) -> None:
        if not self.configured_lobby_id:
            self._active_lobby_id = None
            self._creating_lobby = False
            self._creating_lobby_owner = None
            self._lobby_event = asyncio.Event()
        self._latest_state = None
        self._status = "waiting"
        self._winner = None
        self._hand_num = 0
        self._completed_hands = 0
        self._min_raise = self.big_blind
        self._prev_hand_in_progress = False
        self._prev_round = None
        self._prev_current_bet = 0
        self._prev_winner_ts = None
        self._prev_scores = {}
        self._last_spectator_frame = None

    def _make_dedup_key(self, frame: dict[str, Any]) -> str:
        """Stable key ignoring frame_id/events/last_action so identical polls never bump frame_id."""
        payload = {
            "self": frame.get("self"),
            "world": frame.get("world"),
            "available_actions": frame.get("available_actions"),
        }
        return json.dumps(payload, sort_keys=True, ensure_ascii=False)

    def _resolve_winner_seat_or_name(self, state: dict[str, Any], raw_winner_names: str | None) -> str | None:
        if raw_winner_names:
            first_name = raw_winner_names.split(",")[0].strip()
            for p in state.get("players") or []:
                if isinstance(p, dict) and str(p.get("name", "")).strip() == first_name:
                    pid = str(p.get("id", ""))
                    return self._ep_to_seat.get(pid, first_name)
            return first_name
        players = [p for p in (state.get("players") or []) if isinstance(p, dict)]
        if not players:
            return None
        leader = max(players, key=lambda p: int(p.get("chips") or 0))
        pid = str(leader.get("id", ""))
        return self._ep_to_seat.get(pid, str(leader.get("name") or pid))

    def _update_match_tracking_locked(self, state: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """Update hand/street/min_raise/winner tracking from an upstream `gameState`."""
        events: list[dict[str, Any]] = []
        force_push = False

        hand_in_progress = bool(state.get("handInProgress", False))
        cur_round = str(state.get("currentRound") or "preflop")
        cur_bet = int(state.get("currentBet") or 0)
        winner_obj = state.get("winner") if isinstance(state.get("winner"), dict) else None

        # Hand started
        if hand_in_progress and not self._prev_hand_in_progress:
            self._hand_num += 1
            self._min_raise = self.big_blind
            self._prev_round = cur_round
            self._prev_current_bet = cur_bet
            if self._status == "waiting":
                self._status = "playing"
            events.append(
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": f"德州扑克第 {self._hand_num} 手开始（盲注 {self.small_blind}/{self.big_blind}）。",
                }
            )
            force_push = True
        elif hand_in_progress:
            if cur_round != self._prev_round:
                self._min_raise = self.big_blind
                self._prev_round = cur_round
                self._prev_current_bet = cur_bet
                board_str = " ".join(format_cards(state.get("communityCards")))
                round_cn = ROUND_LABELS.get(cur_round, cur_round)
                events.append(
                    {
                        "urgency": "normal",
                        "trust": "system",
                        "text": f"进入{round_cn}阶段，公共牌：[{board_str}]。",
                    }
                )
            elif cur_bet > self._prev_current_bet:
                self._min_raise = max(self.big_blind, cur_bet - self._prev_current_bet)
                self._prev_current_bet = cur_bet

        # Hand finished
        winner_ts = winner_obj.get("timestamp") if winner_obj else None
        if not hand_in_progress and self._prev_hand_in_progress:
            self._completed_hands += 1
            if winner_obj:
                names = str(winner_obj.get("names") or "未知")
                winnings = int(winner_obj.get("winnings") or 0)
                hand_name = str(winner_obj.get("handName") or "")
                hand_hint = f"（牌型：{hand_name}）" if hand_name else ""
                events.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"本手结算：{names} 赢得底池 {winnings}{hand_hint}。",
                    }
                )
                self._prev_winner_ts = winner_ts
            force_push = True

            # Check tournament score increment (when match_hands == 0)
            score_winner_id: str | None = None
            for p in state.get("players") or []:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id", ""))
                sc = int(p.get("score") or 0)
                prev_sc = self._prev_scores.get(pid, sc)
                if sc > prev_sc:
                    score_winner_id = pid
                self._prev_scores[pid] = sc

            if self.match_hands > 0 and self._completed_hands >= self.match_hands:
                self._status = "finished"
                self._winner = self._resolve_winner_seat_or_name(
                    state, winner_obj.get("names") if winner_obj else None
                )
                events.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"对局结束（已完成 {self._completed_hands} 手）！最终胜者：{self._winner}。",
                    }
                )
            elif self.match_hands == 0 and score_winner_id is not None:
                self._status = "finished"
                self._winner = self._ep_to_seat.get(score_winner_id, score_winner_id)
                events.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"锦标赛结束！总冠军：{self._winner}。",
                    }
                )
        else:
            # Keep baseline scores in sync during waiting / play
            for p in state.get("players") or []:
                if isinstance(p, dict):
                    pid = str(p.get("id", ""))
                    self._prev_scores.setdefault(pid, int(p.get("score") or 0))

        # Open-table semantics: if game didn't legitimately finish and < 2 active players
        # remain between hands (e.g. opponent left), transition cleanly back to waiting.
        active_non_spec = [
            p
            for p in (state.get("players") or [])
            if isinstance(p, dict) and not p.get("isSpectator", False)
        ]
        if self._status == "playing" and not hand_in_progress and len(active_non_spec) < 2:
            self._status = "waiting"
            self._winner = None
            events.append(
                {
                    "urgency": "interrupt",
                    "trust": "system",
                    "text": "对手已离场，当前在座人数不足 2 人，已回到等待新玩家入座状态。",
                }
            )
            for s in self._seats.values():
                me_p = _find_player(state, s.ep_player_id)
                if me_p is not None and not me_p.get("ready"):
                    s.sent_ready = False
                s.awaiting_action_state_sig = None
            force_push = True

        self._prev_hand_in_progress = hand_in_progress
        self._latest_state = state
        return events, force_push

    def _turn_sig(self, state: dict[str, Any], ep_player_id: str | None) -> str:
        me = _find_player(state, ep_player_id) or {}
        return json.dumps(
            [
                self._hand_num,
                str(state.get("currentRound") or "preflop"),
                str(state.get("currentPlayerId") or ""),
                int(state.get("currentBet") or 0),
                int(state.get("totalPot") or 0),
                bool(state.get("handInProgress", False)),
                int(me.get("chips") or 0),
                int(me.get("currentBet") or 0),
                bool(me.get("folded", False)),
            ],
            separators=(",", ":"),
        )

    async def _push_frames_for_state(
        self,
        shared_events: list[dict[str, Any]] | None = None,
        *,
        force: bool = False,
        last_action_msg: str = "局势更新",
        observed_action: dict[str, Any] | None = None,
    ) -> None:
        state = self._latest_state
        if state is None:
            return
        send_tasks = []
        active_actions_for_spec: list[dict[str, Any]] = []
        active_ep_id = str(state.get("currentPlayerId")) if state.get("currentPlayerId") else None

        for seat in list(self._seats.values()):
            raw_seat_events = list(shared_events or []) + list(seat.pending_events)
            preview_actions = compute_available_actions(
                state,
                seat.ep_player_id,
                status=self._status,
                big_blind=self.big_blind,
                min_raise=self._min_raise,
            )
            if seat.ep_player_id and seat.ep_player_id == active_ep_id and preview_actions:
                active_actions_for_spec = preview_actions

            # Action freshness guard: suppress stale pre-action echoes (e.g. chat echo
            # arriving before Elite-Poker finishes processing the submitted action).
            if seat.awaiting_action_state_sig is not None:
                cur_sig = self._turn_sig(state, seat.ep_player_id)
                if cur_sig == seat.awaiting_action_state_sig and preview_actions:
                    if shared_events:
                        seat.pending_events.extend(shared_events)
                    continue
                seat.awaiting_action_state_sig = None

            candidate = build_player_frame(
                seat.seat_id,
                seat.ep_player_id,
                state,
                seat.frame_id + 1,
                status=self._status,
                winner=self._winner,
                hand_num=self._hand_num,
                big_blind=self.big_blind,
                min_raise=self._min_raise,
                events=raw_seat_events,
                last_action={"ok": True, "msg": last_action_msg},
                ep_to_seat=self._ep_to_seat,
            )
            dedup_key = self._make_dedup_key(candidate)
            if not force and not raw_seat_events and dedup_key == seat.last_dedup_key:
                continue

            if (
                seat.ep_player_id
                and seat.ep_player_id == active_ep_id
                and preview_actions
                and not any(e.get("urgency") == "interrupt" for e in candidate["events"])
            ):
                cur_bet = int(state.get("currentBet") or 0)
                candidate["events"].append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"轮到你操作！当前下注：{cur_bet}，底池：{int(state.get('totalPot') or 0)}。",
                    }
                )

            seat.frame_id += 1
            seat.last_dedup_key = dedup_key
            seat.pending_events.clear()
            send_tasks.append(self._send_json(seat.gj_ws, candidate))

        if not active_actions_for_spec and active_ep_id:
            active_actions_for_spec = compute_available_actions(
                state,
                active_ep_id,
                status=self._status,
                big_blind=self.big_blind,
                min_raise=self._min_raise,
            )

        if force or shared_events or observed_action is not None or send_tasks:
            self._spectator_frame_id += 1
            pub_frame = build_spectator_frame(
                state,
                frame_id=self._spectator_frame_id,
                status=self._status,
                winner=self._winner,
                hand_num=self._hand_num,
                big_blind=self.big_blind,
                min_raise=self._min_raise,
                active_available_actions=active_actions_for_spec,
                events=list(shared_events or []),
                last_action={"ok": True, "msg": last_action_msg},
                observed_action=None,
                ep_to_seat=self._ep_to_seat,
                spectator_view="public",
            )
            omni_frame = build_spectator_frame(
                state,
                frame_id=self._spectator_frame_id,
                status=self._status,
                winner=self._winner,
                hand_num=self._hand_num,
                big_blind=self.big_blind,
                min_raise=self._min_raise,
                active_available_actions=active_actions_for_spec,
                events=list(shared_events or []),
                last_action={"ok": True, "msg": last_action_msg},
                observed_action=observed_action,
                ep_to_seat=self._ep_to_seat,
                spectator_view="omniscient",
            )
            self._last_spectator_frame = pub_frame
            self._last_spectator_frames = {"public": pub_frame, "omniscient": omni_frame}
            for spec_ws, spec_view in list(self._spectators.items()):
                send_tasks.append(self._send_json(spec_ws, omni_frame if spec_view == "omniscient" else pub_frame))

        if send_tasks:
            await asyncio.gather(*send_tasks)

    async def _reject_seat(self, seat: _SeatSession, msg: str) -> None:
        seat.awaiting_action_state_sig = None
        state = self._latest_state or {"players": [], "communityCards": [], "totalPot": 0, "currentBet": 0}
        seat.frame_id += 1
        err_frame = build_player_frame(
            seat.seat_id,
            seat.ep_player_id,
            state,
            seat.frame_id,
            status=self._status,
            winner=self._winner,
            hand_num=self._hand_num,
            big_blind=self.big_blind,
            min_raise=self._min_raise,
            events=[{"urgency": "interrupt", "trust": "system", "text": f"动作被拒绝：{msg}"}],
            last_action={"ok": False, "msg": msg},
            ep_to_seat=self._ep_to_seat,
        )
        await self._send_json(seat.gj_ws, err_frame)

    async def _ensure_sat_in_and_ready(self, seat: _SeatSession, state: dict[str, Any]) -> None:
        if seat.ep_ws is None or not seat.joined_lobby or not seat.ep_player_id:
            return
        if self._status == "finished":
            return
        me = _find_player(state, seat.ep_player_id)
        if me is None:
            return
        hand_in_progress = bool(state.get("handInProgress", False))
        if me.get("isSpectator") and not hand_in_progress and not seat.sat_in:
            seat.sat_in = True
            await self._send_json(seat.ep_ws, {"type": "sitIn"})
            return
        if not me.get("isSpectator") and not me.get("ready") and not hand_in_progress and not seat.sent_ready:
            seat.sent_ready = True
            await self._send_json(seat.ep_ws, {"type": "ready"})

    async def _upstream_loop(self, seat: _SeatSession) -> None:
        ep_ws = seat.ep_ws
        assert ep_ws is not None
        try:
            async for raw in ep_ws:
                try:
                    msg = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "turnTimer":
                    continue

                if mtype == "joined":
                    async with self._lock:
                        pid = str(msg.get("playerId", ""))
                        seat.ep_player_id = pid
                        self._ep_to_seat[pid] = seat.seat_id
                        target_lobby = self._active_lobby_id
                        should_create = target_lobby is None and not self._creating_lobby
                        if target_lobby:
                            seat.joining_lobby = True
                        elif should_create:
                            self._creating_lobby = True
                            self._creating_lobby_owner = seat.seat_id
                    if target_lobby:
                        await self._send_json(ep_ws, {"type": "joinLobby", "lobbyId": target_lobby})
                    elif should_create:
                        await self._send_json(ep_ws, {"type": "listLobbies"})
                    else:
                        try:
                            await asyncio.wait_for(self._lobby_event.wait(), timeout=5.0)
                        except TimeoutError:
                            pass
                        lid_to_join: str | None = None
                        async with self._lock:
                            if (
                                self._active_lobby_id
                                and not seat.joined_lobby
                                and not seat.joining_lobby
                            ):
                                seat.joining_lobby = True
                                lid_to_join = self._active_lobby_id
                        if lid_to_join:
                            await self._send_json(ep_ws, {"type": "joinLobby", "lobbyId": lid_to_join})

                elif mtype == "lobbyList":
                    lobbies = msg.get("lobbies") or []
                    found_id: str | None = None
                    for lob in lobbies:
                        if isinstance(lob, dict) and lob.get("name") == self.lobby_name:
                            found_id = str(lob.get("id"))
                            break
                    action_to_send: dict[str, Any] | None = None
                    async with self._lock:
                        if seat.joined_lobby or seat.joining_lobby or seat.creating_lobby_sent:
                            continue
                        if self._active_lobby_id:
                            seat.joining_lobby = True
                            action_to_send = {"type": "joinLobby", "lobbyId": self._active_lobby_id}
                        elif found_id:
                            self._active_lobby_id = found_id
                            self._creating_lobby = False
                            self._creating_lobby_owner = None
                            self._lobby_event.set()
                            seat.joining_lobby = True
                            action_to_send = {"type": "joinLobby", "lobbyId": found_id}
                        elif self._creating_lobby_owner == seat.seat_id:
                            seat.creating_lobby_sent = True
                            action_to_send = {
                                "type": "createLobby",
                                "settings": {
                                    "name": self.lobby_name,
                                    "description": "GameJack v0.1 Bridge Table",
                                    "startingChips": self.starting_chips,
                                    "smallBlind": self.small_blind,
                                    "bigBlind": self.big_blind,
                                    "mode": "tournament",
                                },
                            }
                    if action_to_send is not None:
                        await self._send_json(ep_ws, action_to_send)

                elif mtype in ("lobbyCreated", "joinedLobby"):
                    lid = str(msg.get("lobbyId", ""))
                    async with self._lock:
                        seat.joined_lobby = True
                        seat.joining_lobby = False
                        seat.creating_lobby_sent = False
                        if lid and not self._active_lobby_id:
                            self._active_lobby_id = lid
                        self._creating_lobby = False
                        self._creating_lobby_owner = None
                        self._lobby_event.set()
                        latest = self._latest_state
                    if latest is not None:
                        await self._ensure_sat_in_and_ready(seat, latest)

                elif mtype == "gameState":
                    if not seat.joined_lobby:
                        continue
                    state = msg.get("state")
                    if not isinstance(state, dict):
                        continue
                    async with self._lock:
                        if self._status == "finished":
                            continue
                        shared_events, force = self._update_match_tracking_locked(state)
                        await self._ensure_sat_in_and_ready(seat, state)
                        await self._push_frames_for_state(
                            shared_events=shared_events,
                            force=force,
                            last_action_msg="局势更新",
                        )

                elif mtype == "chat":
                    sender = str(msg.get("sender") or "")
                    text = str(msg.get("message") or "").strip()
                    if not text:
                        continue
                    # Deduplicate lobby-wide chat by letting only the first joined seat broadcast it
                    async with self._lock:
                        first_seat = next(iter(self._seats.values()), None)
                        if first_seat is None or first_seat.seat_id != seat.seat_id:
                            continue
                        if sender.lower() == "dealer":
                            ev = {"urgency": "background", "trust": "system", "text": f"[荷官] {text}"}
                        else:
                            # Map sender name back to seat_id when possible
                            mapped_from = sender
                            for s in self._seats.values():
                                if s.ep_name == sender:
                                    mapped_from = s.seat_id
                                    break
                            ev = {
                                "urgency": "normal",
                                "trust": "player_speech",
                                "from": mapped_from,
                                "text": text[:MAX_SPEECH_LEN],
                            }
                        await self._push_frames_for_state(
                            shared_events=[ev],
                            force=True,
                            last_action_msg=f"发言: {sender}",
                        )

                elif mtype == "system":
                    text = str(msg.get("text") or "").strip()
                    if not text:
                        continue
                    async with self._lock:
                        first_seat = next(iter(self._seats.values()), None)
                        if first_seat is None or first_seat.seat_id != seat.seat_id:
                            continue
                        ev = {"urgency": "normal", "trust": "system", "text": text}
                        await self._push_frames_for_state(
                            shared_events=[ev],
                            force=True,
                            last_action_msg=text,
                        )

                elif mtype == "error":
                    err_text = str(msg.get("message") or "上游 Elite-Poker 报错")
                    logger.warning("上游报错 [%s]: %s", seat.seat_id, err_text)
                    async with self._lock:
                        if not seat.joined_lobby:
                            seat.joining_lobby = False
                            seat.creating_lobby_sent = False
                            if self._creating_lobby_owner == seat.seat_id:
                                self._creating_lobby = False
                                self._creating_lobby_owner = None
                        await self._reject_seat(seat, f"上游错误: {err_text}")

        except websockets.ConnectionClosed:
            logger.info("上游 Elite-Poker 连接断开 [%s]", seat.seat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("上游监听异常 [%s]: %s", seat.seat_id, exc)

    async def _handle_client(self, ws: ServerConnection) -> None:
        seat: _SeatSession | None = None
        is_spectator = False
        try:
            raw_join = await ws.recv()
            try:
                join_msg = json.loads(raw_join)
            except (TypeError, json.JSONDecodeError):
                await self._send_json(ws, {"type": "error", "msg": "握手消息必须是合法 JSON。"})
                return

            if not isinstance(join_msg, dict) or join_msg.get("type") not in ("join", "spectate"):
                await self._send_json(
                    ws, {"type": "error", "msg": "首条消息必须是 type='join' 或 type='spectate'。"}
                )
                return

            player_name = str(join_msg.get("name", "")).strip() or "Anonymous"

            if join_msg.get("type") == "spectate":
                is_spectator = True
                req_view = str(join_msg.get("spectator_view") or "public").strip().lower()
                if req_view not in ("public", "omniscient"):
                    await self._send_json(
                        ws, {"type": "error", "error": "invalid_view", "msg": f"不支持的观战视角: {req_view}"}
                    )
                    return
                granted_view = "public"
                if req_view == "omniscient":
                    req_tok = str(join_msg.get("spectator_token") or "").strip()
                    tok_ok = False
                    if req_tok and self.spectator_tokens:
                        for tok, role in self.spectator_tokens.items():
                            if hmac.compare_digest(req_tok, tok) and role == "omniscient":
                                tok_ok = True
                                break
                    if tok_ok or self.allow_omniscient:
                        granted_view = "omniscient"
                    else:
                        await self._send_json(
                            ws,
                            {
                                "type": "error",
                                "error": "spectator_view_denied",
                                "msg": "全知观战默认关闭，需提供有效 spectator_token 或显式开启 --allow-omniscient-spectator。",
                            },
                        )
                        return
                async with self._lock:
                    self._spectators[ws] = granted_view
                    await self._send_json(
                        ws,
                        {
                            "type": "spectating",
                            "protocol": PROTOCOL_VERSION,
                            "role": "spectator",
                            "spectator_view": granted_view,
                        },
                    )
                    logger.info("旁观者加入 (%s): %s (当前旁观 %d 人)", granted_view, player_name, len(self._spectators))
                    cached_frame = self._last_spectator_frames.get(granted_view)
                    if cached_frame is not None:
                        await self._send_json(ws, cached_frame)

                async for _raw in ws:
                    await self._send_json(
                        ws, {"type": "error", "error": "read_only", "msg": "旁观模式仅支持只读观看，不能提交动作。"}
                    )
                return

            # Connect to upstream Elite-Poker first so join fails cleanly if Node server is down
            try:
                ep_ws = await websockets.connect(self.elite_ws_url, proxy=None)
            except Exception as exc:
                await self._send_json(
                    ws,
                    {"type": "error", "msg": f"无法连接上游 Elite-Poker ({self.elite_ws_url}): {exc}"},
                )
                return

            async with self._lock:
                if len(self._seats) >= self.max_players:
                    await ep_ws.close()
                    await self._send_json(ws, {"type": "error", "msg": "房间已满。"})
                    return
                seat_id = self._allocate_seat_id()
                seat_token = f"tok_{secrets.token_urlsafe(16)}"
                existing_ep_names = {s.ep_name for s in self._seats.values()}
                ep_name = sanitize_ep_name(player_name, existing_ep_names, fallback=seat_id)
                seat = _SeatSession(
                    seat_id=seat_id,
                    seat_token=seat_token,
                    name=player_name,
                    ep_name=ep_name,
                    gj_ws=ws,
                    ep_ws=ep_ws,
                )
                self._seats[seat_id] = seat
                self._token_to_seat[seat_token] = seat_id

            await self._send_json(
                ws,
                {
                    "type": "joined",
                    "seat_token": seat_token,
                    "seat_id": seat_id,
                    "protocol": PROTOCOL_VERSION,
                },
            )
            logger.info("玩家加入: %s (%s) -> %s", player_name, ep_name, seat_id)

            seat.upstream_task = asyncio.create_task(self._upstream_loop(seat))
            await self._send_json(ep_ws, {"type": "join", "name": ep_name})

            # Send initial waiting frame immediately
            async with self._lock:
                seat.frame_id += 1
                init_state = self._latest_state or {"players": [], "communityCards": [], "totalPot": 0, "currentBet": 0}
                waiting_frame = build_player_frame(
                    seat.seat_id,
                    seat.ep_player_id,
                    init_state,
                    seat.frame_id,
                    status=self._status,
                    winner=self._winner,
                    hand_num=self._hand_num,
                    big_blind=self.big_blind,
                    min_raise=self._min_raise,
                    events=[
                        {
                            "urgency": "normal",
                            "trust": "system",
                            "text": f"已连接 Elite-Poker 牌桌（{self.lobby_name}），正在入座等待开局...",
                        }
                    ],
                    last_action={"ok": True, "msg": "已加入房间"},
                    ep_to_seat=self._ep_to_seat,
                )
                await self._send_json(ws, waiting_frame)

            # Main GameJack action loop
            async for raw_msg in ws:
                try:
                    msg = json.loads(raw_msg)
                except (TypeError, json.JSONDecodeError):
                    async with self._lock:
                        await self._reject_seat(seat, "消息不是合法的 JSON 格式。")
                    continue

                if not isinstance(msg, dict) or msg.get("type") != "semantic_action":
                    async with self._lock:
                        await self._reject_seat(seat, "仅支持 type='semantic_action' 消息。")
                    continue

                if msg.get("seat_token") != seat.seat_token:
                    async with self._lock:
                        await self._reject_seat(seat, "seat_token 校验失败，拒绝越权操作。")
                    continue

                await self._handle_semantic_action(seat, msg)

        except websockets.ConnectionClosed:
            logger.info("连接断开: %s", "旁观者" if is_spectator else (seat.seat_id if seat else "未入座客户端"))
        finally:
            if is_spectator:
                async with self._lock:
                    self._spectators.pop(ws, None)
            elif seat is not None:
                await self._close_upstream(seat)
                async with self._lock:
                    self._seats.pop(seat.seat_id, None)
                    self._token_to_seat.pop(seat.seat_token, None)
                    if seat.ep_player_id:
                        self._ep_to_seat.pop(seat.ep_player_id, None)
                    if not self._seats:
                        self._reset_match_state_locked()

    async def _handle_semantic_action(self, seat: _SeatSession, msg: dict[str, Any]) -> None:
        raw_thought = msg.get("thought")
        clean_thought = (
            raw_thought.strip()[:500]
            if isinstance(raw_thought, str) and raw_thought.strip()
            else None
        )
        frame_id = msg.get("frame_id")
        action = msg.get("action")
        params = msg.get("params", {})

        async with self._lock:
            state = self._latest_state
            if state is None or self._status != "playing":
                await self._reject_seat(seat, "当前不在对局进行中，无法操作。")
                return
            if not isinstance(frame_id, int) or isinstance(frame_id, bool) or frame_id != seat.frame_id:
                await self._reject_seat(
                    seat,
                    f"frame_id 过期或无效（收到 {frame_id}，当前应为 {seat.frame_id}），请基于最新帧重新操作。",
                )
                return
            if not isinstance(params, dict):
                await self._reject_seat(seat, "params 必须是 JSON 对象。")
                return

            legal = compute_available_actions(
                state,
                seat.ep_player_id,
                status=self._status,
                big_blind=self.big_blind,
                min_raise=self._min_raise,
            )
            legal_map = {a["action"]: a for a in legal}
            if not isinstance(action, str) or action not in legal_map:
                await self._reject_seat(
                    seat,
                    f"当前不允许动作 '{action}'，合法动作：{sorted(legal_map.keys())}。",
                )
                return

            clean_speech: str | None = None
            if action == "resign":
                speech = params.get("speech")
                if speech is not None:
                    if not isinstance(speech, str):
                        await self._reject_seat(seat, "speech 必须是字符串。")
                        return
                    stripped = speech.strip()
                    if stripped:
                        clean_speech = stripped[:MAX_SPEECH_LEN]

                # Choose highest-chip remaining non-spectator opponent as winner
                candidates = [
                    p
                    for p in (state.get("players") or [])
                    if isinstance(p, dict)
                    and p.get("id") != seat.ep_player_id
                    and not p.get("isSpectator", False)
                ]
                if not candidates:
                    candidates = [
                        p
                        for p in (state.get("players") or [])
                        if isinstance(p, dict) and p.get("id") != seat.ep_player_id
                    ]
                if candidates:
                    win_p = max(candidates, key=lambda p: int(p.get("chips") or 0))
                    win_ep_id = str(win_p.get("id", ""))
                    winner = self._ep_to_seat.get(win_ep_id, str(win_p.get("name") or win_ep_id))
                else:
                    winner = None

                self._status = "finished"
                self._winner = winner
                win_label = winner or "无"
                resign_sys_text = f"{seat.name}（{seat.seat_id}）主动认输！{win_label} 获胜，本局结束。"

                observed = {
                    "from": seat.seat_id,
                    "action": "resign",
                    "params": {"speech": clean_speech} if clean_speech else {},
                }
                if clean_thought:
                    observed["thought"] = clean_thought

                send_tasks = []
                for s in list(self._seats.values()):
                    ev_list: list[dict[str, Any]] = []
                    if clean_speech:
                        ev_list.append(
                            {
                                "urgency": "background" if s.seat_id == seat.seat_id else "normal",
                                "trust": "player_speech",
                                "from": seat.seat_id,
                                "text": clean_speech,
                            }
                        )
                    ev_list.append(
                        {
                            "urgency": "interrupt",
                            "trust": "system",
                            "text": resign_sys_text,
                        }
                    )
                    s.frame_id += 1
                    end_frame = build_player_frame(
                        s.seat_id,
                        s.ep_player_id,
                        state,
                        s.frame_id,
                        status="finished",
                        winner=winner,
                        hand_num=self._hand_num,
                        big_blind=self.big_blind,
                        min_raise=self._min_raise,
                        events=ev_list,
                        last_action={"ok": True, "msg": resign_sys_text},
                        ep_to_seat=self._ep_to_seat,
                    )
                    s.last_dedup_key = self._make_dedup_key(end_frame)
                    send_tasks.append(self._send_json(s.gj_ws, end_frame))

                spec_events: list[dict[str, Any]] = []
                if clean_speech:
                    spec_events.append(
                        {
                            "urgency": "normal",
                            "trust": "player_speech",
                            "from": seat.seat_id,
                            "text": clean_speech,
                        }
                    )
                spec_events.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": resign_sys_text,
                    }
                )
                self._spectator_frame_id += 1
                pub_frame = build_spectator_frame(
                    state,
                    frame_id=self._spectator_frame_id,
                    status="finished",
                    winner=winner,
                    hand_num=self._hand_num,
                    big_blind=self.big_blind,
                    min_raise=self._min_raise,
                    active_available_actions=[],
                    events=spec_events,
                    last_action={"ok": True, "msg": resign_sys_text},
                    observed_action=None,
                    ep_to_seat=self._ep_to_seat,
                    spectator_view="public",
                )
                omni_frame = build_spectator_frame(
                    state,
                    frame_id=self._spectator_frame_id,
                    status="finished",
                    winner=winner,
                    hand_num=self._hand_num,
                    big_blind=self.big_blind,
                    min_raise=self._min_raise,
                    active_available_actions=[],
                    events=spec_events,
                    last_action={"ok": True, "msg": resign_sys_text},
                    observed_action=observed,
                    ep_to_seat=self._ep_to_seat,
                    spectator_view="omniscient",
                )
                self._last_spectator_frame = pub_frame
                self._last_spectator_frames = {"public": pub_frame, "omniscient": omni_frame}
                for sw, sv in list(self._spectators.items()):
                    send_tasks.append(self._send_json(sw, omni_frame if sv == "omniscient" else pub_frame))
                ep_ws_resign = seat.ep_ws
            else:
                ep_ws_resign = None

            if action == "resign":
                logger.info(
                    "主动认输 [%s] -> 胜者: %s%s",
                    seat.seat_id,
                    winner,
                    " [含思考]" if clean_thought else "",
                )
            else:
                ep_payload: dict[str, Any] = {"type": "action", "action": action}

                if action == "raise":
                    amount = params.get("amount")
                    if isinstance(amount, bool) or not isinstance(amount, int):
                        await self._reject_seat(seat, "amount 必须是整数。")
                        return
                    spec = legal_map["raise"]["params"]["amount"]
                    if not (spec["min"] <= amount <= spec["max"]):
                        await self._reject_seat(
                            seat,
                            f"加注额 amount 必须在 {spec['min']}~{spec['max']} 之间（收到 {amount}）。",
                        )
                        return
                    ep_payload["amount"] = amount
                    speech = params.get("speech")
                    if speech is not None:
                        if not isinstance(speech, str):
                            await self._reject_seat(seat, "speech 必须是字符串。")
                            return
                        stripped = speech.strip()
                        if stripped:
                            clean_speech = stripped[:MAX_SPEECH_LEN]

                ep_ws = seat.ep_ws
                if ep_ws is None:
                    await self._reject_seat(seat, "上游 Elite-Poker 连接不可用。")
                    return

                # Update spectator-only observed_action (NEVER sent upstream or to opponents!)
                observed = {
                    "from": seat.seat_id,
                    "action": action,
                    "params": dict(params),
                }
                if clean_thought:
                    observed["thought"] = clean_thought

                # Mark pre-action signature so any stale echo before Elite-Poker processes
                # this action is suppressed for the acting seat.
                seat.awaiting_action_state_sig = self._turn_sig(state, seat.ep_player_id)

                # Emit thought immediately to spectators ONLY while forwarding action upstream
                self._spectator_frame_id += 1
                pub_frame = build_spectator_frame(
                    state,
                    frame_id=self._spectator_frame_id,
                    status=self._status,
                    winner=self._winner,
                    hand_num=self._hand_num,
                    big_blind=self.big_blind,
                    min_raise=self._min_raise,
                    active_available_actions=legal,
                    events=[],
                    last_action={"ok": True, "msg": f"{seat.seat_id} 执行 {action}"},
                    observed_action=None,
                    ep_to_seat=self._ep_to_seat,
                    spectator_view="public",
                )
                omni_frame = build_spectator_frame(
                    state,
                    frame_id=self._spectator_frame_id,
                    status=self._status,
                    winner=self._winner,
                    hand_num=self._hand_num,
                    big_blind=self.big_blind,
                    min_raise=self._min_raise,
                    active_available_actions=legal,
                    events=[],
                    last_action={"ok": True, "msg": f"{seat.seat_id} 执行 {action}"},
                    observed_action=observed,
                    ep_to_seat=self._ep_to_seat,
                    spectator_view="omniscient",
                )
                self._last_spectator_frame = pub_frame
                self._last_spectator_frames = {"public": pub_frame, "omniscient": omni_frame}
                spec_tasks = [self._send_json(sw, omni_frame if sv == "omniscient" else pub_frame) for sw, sv in list(self._spectators.items())]

        if action == "resign":
            if ep_ws_resign is not None:
                if clean_speech:
                    await self._send_json(ep_ws_resign, {"type": "chat", "message": clean_speech})
                await self._send_json(ep_ws_resign, {"type": "action", "action": "fold"})
            if send_tasks:
                await asyncio.gather(*send_tasks)
            return

        # Forward to Elite-Poker outside lock: ACTION FIRST, then optional speech chat!
        logger.info(
            "动作转发 [%s]: %s %s%s",
            seat.seat_id,
            action,
            params,
            " [含思考]" if clean_thought else "",
        )
        await self._send_json(ep_ws, ep_payload)
        if clean_speech:
            await self._send_json(ep_ws, {"type": "chat", "message": clean_speech})
        if spec_tasks:
            await asyncio.gather(*spec_tasks)
