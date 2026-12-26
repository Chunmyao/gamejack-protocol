"""GameJack v0.1 — Pure logic engine for 2-player Liar's Dice.

Strict guarantees:
1. Per-seat view isolation: a player's semantic_frame never contains any
   opponent's private dice while hidden.
2. Dynamic self-describing available_actions: non-active players (and finished
   games) always receive [].
3. Explicit trust tagging: system events use trust="system"; player speech
   uses trust="player_speech" with "from".
4. ARIA-inspired urgency tiers: "interrupt", "normal", "background".
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "gamejack/0.1"
SEAT_IDS = ("player_1", "player_2")
INITIAL_DICE = 5
MAX_SPEECH_LEN = 200


@dataclass
class PlayerState:
    seat_id: str
    name: str
    dice_count: int = INITIAL_DICE
    dice: list[int] = field(default_factory=list)


class LiarsDiceGame:
    """2-player Liar's Dice (no wilds in v0.1 for crisp, unambiguous rules)."""

    def __init__(
        self,
        initial_dice: int = INITIAL_DICE,
        rng: random.Random | None = None,
    ) -> None:
        self.initial_dice = initial_dice
        self.rng = rng or random.Random()
        self.status: str = "waiting"  # waiting | playing | finished
        self.players: dict[str, PlayerState] = {}
        self.round_num: int = 0
        self.turn_num: int = 0
        self.active_seat: str | None = None
        self.current_bid: dict[str, Any] | None = None  # {quantity, face, by}
        self.winner: str | None = None
        self.frame_ids: dict[str, int] = {}

    def add_player(self, name: str) -> str:
        """Assign the next available seat_id and return it."""
        if len(self.players) >= len(SEAT_IDS):
            raise ValueError("房间已满（最多 2 人）")
        seat_id = SEAT_IDS[len(self.players)]
        clean_name = (name or seat_id).strip()[:32] or seat_id
        self.players[seat_id] = PlayerState(
            seat_id=seat_id,
            name=clean_name,
            dice_count=self.initial_dice,
            dice=[],
        )
        self.frame_ids[seat_id] = 0
        return seat_id

    @property
    def is_full(self) -> bool:
        return len(self.players) == len(SEAT_IDS)

    def _other_seat(self, seat_id: str) -> str:
        return "player_2" if seat_id == "player_1" else "player_1"

    def _total_dice(self) -> int:
        return sum(p.dice_count for p in self.players.values())

    def _roll_all_dice(self) -> None:
        for player in self.players.values():
            player.dice = sorted(
                self.rng.randint(1, 6) for _ in range(player.dice_count)
            )

    def start_game(self, starting_seat: str = "player_1") -> dict[str, dict[str, Any]]:
        """Start the match once both seats are filled; return per-seat frames."""
        if not self.is_full:
            raise ValueError("人数不足，无法开局")
        self.status = "playing"
        self.round_num = 1
        self.turn_num = 1
        self.winner = None
        self.current_bid = None
        self.active_seat = starting_seat
        self._roll_all_dice()

        frames: dict[str, dict[str, Any]] = {}
        for seat_id, player in self.players.items():
            opp = self.players[self._other_seat(seat_id)]
            events: list[dict[str, Any]] = [
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": (
                        f"游戏开始！《吹牛骰子》第 1 轮（1 点为普通点数，非万能牌）。"
                        f"对手是 {opp.name}（{opp.dice_count} 颗骰子）。"
                        f"你的手牌：{player.dice}。"
                    ),
                }
            ]
            if seat_id == self.active_seat:
                events.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"轮到你先手叫点。你的手牌：{player.dice}。",
                    }
                )
            else:
                events.append(
                    {
                        "urgency": "normal",
                        "trust": "system",
                        "text": f"等待对手 {opp.name} 先手叫点。",
                    }
                )
            frames[seat_id] = self.build_frame(
                seat_id=seat_id,
                events=events,
                last_action={"ok": True, "msg": "游戏开始"},
            )
        return frames

    def build_waiting_frame(self, seat_id: str) -> dict[str, Any]:
        """Build initial waiting-room frame for the first connected player."""
        return self.build_frame(
            seat_id=seat_id,
            events=[
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": f"已入座（{seat_id}），等待另一位玩家加入...",
                }
            ],
            last_action={"ok": True, "msg": "已加入房间"},
        )

    def _build_available_actions(self, seat_id: str) -> list[dict[str, Any]]:
        if self.status != "playing" or self.active_seat != seat_id:
            return []

        total_dice = self._total_dice()
        actions: list[dict[str, Any]] = []

        if self.current_bid is None:
            actions.append(
                {
                    "action": "bid",
                    "label": "首次叫点",
                    "desc": (
                        f"报出你猜测全场至少有多少个某点数"
                        f"（数量 1~{total_dice}，点数 1~6，1 点为普通点数），可附带一句发言"
                    ),
                    "params": {
                        "quantity": {"type": "int", "min": 1, "max": total_dice},
                        "face": {"type": "int", "min": 1, "max": 6},
                        "speech": {"type": "string", "optional": True},
                    },
                }
            )
        else:
            cur_qty = self.current_bid["quantity"]
            cur_face = self.current_bid["face"]
            can_raise = not (cur_qty >= total_dice and cur_face >= 6)
            if can_raise:
                min_qty = cur_qty + 1 if cur_face == 6 else cur_qty
                if cur_face == 6:
                    rule_hint = f"数量必须 >= {min_qty}，点数 1~6"
                else:
                    rule_hint = (
                        f"数量 > {cur_qty}（点数 1~6），"
                        f"或数量 = {cur_qty} 且点数 > {cur_face}"
                    )
                actions.append(
                    {
                        "action": "bid",
                        "label": "继续叫点",
                        "desc": f"报出比当前 {cur_qty}个{cur_face} 更大的点数（{rule_hint}），可附带一句发言",
                        "params": {
                            "quantity": {
                                "type": "int",
                                "min": min_qty,
                                "max": total_dice,
                            },
                            "face": {"type": "int", "min": 1, "max": 6},
                            "speech": {"type": "string", "optional": True},
                        },
                    }
                )
            actions.append(
                {
                    "action": "challenge",
                    "label": "开盅质疑",
                    "desc": f"质疑上一家的叫点（{cur_qty}个{cur_face}）并开盅结算",
                    "params": {},
                }
            )

        return actions

    def _build_summary_text(self, seat_id: str) -> str:
        player = self.players[seat_id]
        opponents = [
            p for sid, p in self.players.items() if sid != seat_id
        ]
        opp_text = (
            ", ".join(f"{o.name}({o.dice_count}颗)" for o in opponents)
            if opponents
            else "等待加入"
        )
        if self.status == "waiting":
            return f"等待开局 | 你的座位: {seat_id} | 对手: {opp_text}"
        if self.status == "finished":
            win_text = "你获胜了！" if self.winner == seat_id else "你落败了。"
            return f"游戏结束 | {win_text} | 你的剩余骰子: {player.dice_count}颗 | 对手: {opp_text}"

        bid_text = (
            f"{self.current_bid['quantity']}个{self.current_bid['face']}"
            if self.current_bid
            else "暂无叫点"
        )
        turn_text = "轮到你操作" if self.active_seat == seat_id else "等待对手操作"
        return (
            f"第 {self.round_num} 轮 第 {self.turn_num} 手 | "
            f"你的手牌: {player.dice} ({player.dice_count}颗) | "
            f"对手: {opp_text} | 当前叫点: {bid_text} | {turn_text}"
        )

    def build_frame(
        self,
        seat_id: str,
        events: list[dict[str, Any]],
        last_action: dict[str, Any],
    ) -> dict[str, Any]:
        """Build a strictly view-isolated semantic_frame for seat_id."""
        player = self.players[seat_id]
        self.frame_ids[seat_id] = self.frame_ids.get(seat_id, 0) + 1
        frame_id = self.frame_ids[seat_id]

        # Hard isolation: opponents ONLY expose id, name, dice_count.
        opponents = [
            {
                "id": opp.seat_id,
                "name": opp.name,
                "dice_count": opp.dice_count,
            }
            for sid, opp in self.players.items()
            if sid != seat_id
        ]

        public_bid = (
            {
                "quantity": self.current_bid["quantity"],
                "face": self.current_bid["face"],
            }
            if self.current_bid is not None
            else None
        )

        available_actions = self._build_available_actions(seat_id)
        if self.status == "waiting":
            turn_phase = "waiting_for_players"
        elif self.status == "finished":
            turn_phase = "finished"
        elif available_actions:
            turn_phase = "your_turn"
        else:
            turn_phase = "waiting_for_opponent"

        return {
            "type": "semantic_frame",
            "protocol": PROTOCOL_VERSION,
            "frame_id": frame_id,
            "summary_text": self._build_summary_text(seat_id),
            "self": {
                "id": player.seat_id,
                "private": {"dice": list(player.dice)},
                "public": {"dice_count": player.dice_count},
            },
            "world": {
                "status": self.status,
                "turn_phase": turn_phase,
                "round": self.round_num,
                "turn": self.turn_num,
                "active_seat": self.active_seat,
                "winner": self.winner,
                "current_bid": public_bid,
                "opponents": opponents,
            },
            "last_action": last_action,
            "events": events,
            "available_actions": available_actions,
        }

    def _reject(self, seat_id: str, msg: str) -> dict[str, dict[str, Any]]:
        """Return an error semantic_frame ONLY to the offending seat without mutating state."""
        return {
            seat_id: self.build_frame(
                seat_id=seat_id,
                events=[
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"动作被拒绝：{msg}",
                    }
                ],
                last_action={"ok": False, "msg": msg},
            )
        }

    def apply_action(
        self,
        seat_id: str,
        frame_id: Any,
        action: Any,
        params: Any,
    ) -> tuple[bool, dict[str, dict[str, Any]]]:
        """Validate and apply a semantic_action.

        Returns (ok, frames_by_seat). On failure, game state is untouched.
        """
        if seat_id not in self.players:
            raise ValueError(f"未知座位: {seat_id}")

        if self.status != "playing":
            return False, self._reject(seat_id, "当前不在对局进行中，无法操作。")

        if self.active_seat != seat_id:
            return False, self._reject(seat_id, "现在不是你的回合，请等待对手操作。")

        expected_fid = self.frame_ids.get(seat_id, 0)
        if not isinstance(frame_id, int) or isinstance(frame_id, bool) or frame_id != expected_fid:
            return False, self._reject(
                seat_id,
                f"frame_id 过期或无效（收到 {frame_id}，当前应为 {expected_fid}），请基于最新帧重新操作。",
            )

        if not isinstance(params, dict):
            return False, self._reject(seat_id, "params 必须是 JSON 对象。")

        legal_action_names = {a["action"] for a in self._build_available_actions(seat_id)}
        if not isinstance(action, str) or action not in legal_action_names:
            return False, self._reject(
                seat_id,
                f"当前不允许动作 '{action}'，合法动作：{sorted(legal_action_names)}。",
            )

        if action == "bid":
            return self._handle_bid(seat_id, params)
        if action == "challenge":
            return self._handle_challenge(seat_id)

        return False, self._reject(seat_id, f"未知动作：{action}")

    def _handle_bid(
        self,
        seat_id: str,
        params: dict[str, Any],
    ) -> tuple[bool, dict[str, dict[str, Any]]]:
        quantity = params.get("quantity")
        face = params.get("face")
        speech = params.get("speech")

        if isinstance(quantity, bool) or not isinstance(quantity, int):
            return False, self._reject(seat_id, "quantity 必须是整数。")
        if isinstance(face, bool) or not isinstance(face, int):
            return False, self._reject(seat_id, "face 必须是整数。")

        total_dice = self._total_dice()
        if not (1 <= quantity <= total_dice):
            return False, self._reject(
                seat_id, f"quantity 必须在 1~{total_dice} 之间（收到 {quantity}）。"
            )
        if not (1 <= face <= 6):
            return False, self._reject(
                seat_id, f"face 必须在 1~6 之间（收到 {face}）。"
            )

        if self.current_bid is not None:
            cur_q = self.current_bid["quantity"]
            cur_f = self.current_bid["face"]
            if not (quantity > cur_q or (quantity == cur_q and face > cur_f)):
                return False, self._reject(
                    seat_id,
                    f"新叫点 {quantity}个{face} 必须严格大于当前叫点 {cur_q}个{cur_f}。",
                )

        clean_speech: str | None = None
        if speech is not None:
            if not isinstance(speech, str):
                return False, self._reject(seat_id, "speech 必须是字符串。")
            stripped = speech.strip()
            if stripped:
                clean_speech = stripped[:MAX_SPEECH_LEN]

        # Valid bid: mutate state
        self.current_bid = {"quantity": quantity, "face": face, "by": seat_id}
        self.turn_num += 1
        next_seat = self._other_seat(seat_id)
        self.active_seat = next_seat

        actor = self.players[seat_id]
        other = self.players[next_seat]

        actor_events: list[dict[str, Any]] = [
            {
                "urgency": "normal",
                "trust": "system",
                "text": f"你叫点了：{quantity}个{face}。等待对手 {other.name} 操作。",
            }
        ]
        if clean_speech:
            actor_events.append(
                {
                    "urgency": "background",
                    "trust": "player_speech",
                    "from": seat_id,
                    "text": clean_speech,
                }
            )

        other_events: list[dict[str, Any]] = []
        if clean_speech:
            other_events.append(
                {
                    "urgency": "normal",
                    "trust": "player_speech",
                    "from": seat_id,
                    "text": clean_speech,
                }
            )
        other_events.append(
            {
                "urgency": "interrupt",
                "trust": "system",
                "text": (
                    f"对手 {actor.name} 叫点：{quantity}个{face}。"
                    f"轮到你操作！你的手牌：{other.dice}。"
                ),
            }
        )

        frames = {
            seat_id: self.build_frame(
                seat_id=seat_id,
                events=actor_events,
                last_action={"ok": True, "msg": f"你叫点：{quantity}个{face}"},
            ),
            next_seat: self.build_frame(
                seat_id=next_seat,
                events=other_events,
                last_action={"ok": True, "msg": f"对手叫点：{quantity}个{face}"},
            ),
        }
        return True, frames

    def _handle_challenge(
        self,
        challenger_id: str,
    ) -> tuple[bool, dict[str, dict[str, Any]]]:
        assert self.current_bid is not None
        bidder_id = self.current_bid["by"]
        bid_qty = self.current_bid["quantity"]
        bid_face = self.current_bid["face"]

        challenger = self.players[challenger_id]
        bidder = self.players[bidder_id]

        # Snapshot revealed hands before next round re-roll
        p1 = self.players["player_1"]
        p2 = self.players["player_2"]
        actual_count = p1.dice.count(bid_face) + p2.dice.count(bid_face)

        if actual_count >= bid_qty:
            loser_id = challenger_id
            outcome_text = (
                f"叫点成立！全场共有 {actual_count} 个 {bid_face}（>= {bid_qty}），"
                f"质疑者 {challenger.name} 失去 1 颗骰子！"
            )
        else:
            loser_id = bidder_id
            outcome_text = (
                f"质疑成功！全场只有 {actual_count} 个 {bid_face}（< {bid_qty}），"
                f"叫点者 {bidder.name} 失去 1 颗骰子！"
            )

        loser = self.players[loser_id]
        loser.dice_count -= 1

        reveal_text = (
            f"{challenger.name} 选择开盅质疑 {bidder.name} 的 {bid_qty}个{bid_face}！"
            f"开盅亮牌：{p1.name} {p1.dice}，{p2.name} {p2.dice}。{outcome_text}"
        )

        # Check game over
        if loser.dice_count <= 0:
            winner_id = self._other_seat(loser_id)
            winner = self.players[winner_id]
            self.status = "finished"
            self.winner = winner_id
            self.active_seat = None
            self.current_bid = None
            loser.dice = []

            frames: dict[str, dict[str, Any]] = {}
            for sid in SEAT_IDS:
                end_msg = (
                    f"游戏结束！{winner.name}（{winner_id}）获胜！"
                    + (" 恭喜你赢下本局！" if sid == winner_id else " 你已没有剩余骰子。")
                )
                frames[sid] = self.build_frame(
                    seat_id=sid,
                    events=[
                        {
                            "urgency": "interrupt",
                            "trust": "system",
                            "text": reveal_text,
                        },
                        {
                            "urgency": "interrupt",
                            "trust": "system",
                            "text": end_msg,
                        },
                    ],
                    last_action={"ok": True, "msg": f"开盅结算完成，{winner.name} 获胜"},
                )
            return True, frames

        # Start next round; loser starts first
        self.round_num += 1
        self.turn_num = 1
        self.current_bid = None
        self.active_seat = loser_id
        self._roll_all_dice()

        frames = {}
        for sid in SEAT_IDS:
            me = self.players[sid]
            opp = self.players[self._other_seat(sid)]
            ev: list[dict[str, Any]] = [
                {
                    "urgency": "interrupt",
                    "trust": "system",
                    "text": reveal_text,
                },
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": (
                        f"进入第 {self.round_num} 轮。"
                        f"你剩余 {me.dice_count} 颗骰子，新牌：{me.dice}；"
                        f"对手 {opp.name} 剩余 {opp.dice_count} 颗。"
                    ),
                },
            ]
            if sid == self.active_seat:
                ev.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"轮到你先手叫点！你的手牌：{me.dice}。",
                    }
                )
            else:
                ev.append(
                    {
                        "urgency": "normal",
                        "trust": "system",
                        "text": f"等待对手 {opp.name} 先手叫点。",
                    }
                )
            frames[sid] = self.build_frame(
                seat_id=sid,
                events=ev,
                last_action={"ok": True, "msg": f"开盅结算完成，进入第 {self.round_num} 轮"},
            )
        return True, frames
