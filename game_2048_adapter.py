"""GameJack v0.1 Adapter for the open-source `term2048` game engine.

Zero 2048 rules are rewritten here: all board mechanics, tile merging,
scoring, win/loss checks come directly from `term2048.board.Board`.
This file is purely a thin GameJack protocol adapter.
"""

from __future__ import annotations

import copy
from typing import Any

from term2048.board import Board

PROTOCOL_VERSION = "gamejack/0.1"

DIRECTIONS: dict[str, tuple[int, str, str]] = {
    "up": (Board.UP, "向上滑动", "将所有方块向上滑动并合并"),
    "down": (Board.DOWN, "向下滑动", "将所有方块向下滑动并合并"),
    "left": (Board.LEFT, "向左滑动", "将所有方块向左滑动并合并"),
    "right": (Board.RIGHT, "向右滑动", "将所有方块向右滑动并合并"),
}


class Game2048Adapter:
    """Thin GameJack v0.1 protocol adapter wrapping `term2048.board.Board`."""

    max_players: int = 1

    def __init__(self, goal: int = 2048, size: int = 4) -> None:
        self.goal = goal
        self.size = size
        self.board = Board(goal=goal, size=size)
        self.status: str = "waiting"  # waiting | playing | finished
        self.players: dict[str, dict[str, Any]] = {}
        self.active_seat: str | None = None
        self.winner: str | None = None
        self.score: int = 0
        self.turn_num: int = 0
        self.frame_ids: dict[str, int] = {}

    @property
    def is_full(self) -> bool:
        return len(self.players) >= self.max_players

    def add_player(self, name: str) -> str:
        if self.is_full:
            raise ValueError("房间已满（单人游戏最多 1 人）")
        seat_id = "player_1"
        clean_name = (name or seat_id).strip()[:32] or seat_id
        self.players[seat_id] = {"seat_id": seat_id, "name": clean_name}
        self.frame_ids[seat_id] = 0
        return seat_id

    def start_game(self) -> dict[str, dict[str, Any]]:
        if not self.is_full:
            raise ValueError("人数不足，无法开局")
        self.status = "playing"
        self.active_seat = "player_1"
        self.turn_num = 1
        self.score = 0
        self.winner = None
        self.board = Board(goal=self.goal, size=self.size)

        return {
            "player_1": self.build_frame(
                seat_id="player_1",
                events=[
                    {
                        "urgency": "normal",
                        "trust": "system",
                        "text": (
                            f"游戏开始！单人《2048》（底层引擎：term2048），"
                            f"目标合成 {self.goal} 方块。"
                        ),
                    },
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"轮到你操作。{self._board_brief()}",
                    },
                ],
                last_action={"ok": True, "msg": "2048 对局开始"},
            )
        }

    def build_waiting_frame(self, seat_id: str) -> dict[str, Any]:
        return self.build_frame(
            seat_id=seat_id,
            events=[
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": "已入座，正在初始化 2048 棋盘...",
                }
            ],
            last_action={"ok": True, "msg": "已加入房间"},
        )

    def _max_tile(self) -> int:
        return max(cell for row in self.board.cells for cell in row)

    def _board_brief(self) -> str:
        rows = " / ".join(str(row) for row in self.board.cells)
        return f"当前分数 {self.score}，最大方块 {self._max_tile()}，棋盘：{rows}"

    def _can_move_direction(self, dir_code: int) -> bool:
        """Ask a cloned `term2048.Board` whether `dir_code` changes the board."""
        probe = copy.deepcopy(self.board)
        before = [row[:] for row in probe.cells]
        probe.move(dir_code, add_tile=False)
        return probe.cells != before

    def _build_available_actions(self, seat_id: str) -> list[dict[str, Any]]:
        if self.status != "playing" or self.active_seat != seat_id:
            return []
        actions: list[dict[str, Any]] = []
        for action_name, (dir_code, label, desc) in DIRECTIONS.items():
            if self._can_move_direction(dir_code):
                actions.append(
                    {
                        "action": action_name,
                        "label": label,
                        "desc": desc,
                        "params": {},
                    }
                )
        return actions

    def _build_summary_text(self, seat_id: str) -> str:
        if self.status == "finished":
            result = f"达成 {self.goal} 胜利！" if self.winner == seat_id else "无路可走，游戏结束。"
            return f"2048 结束 | {result} | 最终分数: {self.score} | 最大方块: {self._max_tile()}"
        return (
            f"2048 第 {self.turn_num} 步 | 分数: {self.score} | "
            f"最大方块: {self._max_tile()}/{self.goal} | "
            f"空位: {len(self.board.getEmptyCells())} | "
            f"棋盘: {' / '.join(str(r) for r in self.board.cells)}"
        )

    def build_frame(
        self,
        seat_id: str,
        events: list[dict[str, Any]],
        last_action: dict[str, Any],
    ) -> dict[str, Any]:
        self.frame_ids[seat_id] = self.frame_ids.get(seat_id, 0) + 1
        frame_id = self.frame_ids[seat_id]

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
                "id": seat_id,
                "private": {},
                "public": {
                    "score": self.score,
                    "turn": self.turn_num,
                },
            },
            "world": {
                "game": "2048",
                "status": self.status,
                "turn_phase": turn_phase,
                "turn": self.turn_num,
                "active_seat": self.active_seat,
                "winner": self.winner,
                "score": self.score,
                "max_tile": self._max_tile(),
                "goal": self.goal,
                "empty_cells": len(self.board.getEmptyCells()),
                "board": [row[:] for row in self.board.cells],
                "opponents": [],
            },
            "last_action": last_action,
            "events": events,
            "available_actions": available_actions,
        }

    def _reject(self, seat_id: str, msg: str) -> dict[str, dict[str, Any]]:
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
        if seat_id not in self.players:
            raise ValueError(f"未知座位: {seat_id}")
        if self.status != "playing":
            return False, self._reject(seat_id, "当前不在对局进行中，无法操作。")
        if self.active_seat != seat_id:
            return False, self._reject(seat_id, "现在不是你的回合。")

        expected_fid = self.frame_ids.get(seat_id, 0)
        if not isinstance(frame_id, int) or isinstance(frame_id, bool) or frame_id != expected_fid:
            return False, self._reject(
                seat_id,
                f"frame_id 过期或无效（收到 {frame_id}，当前应为 {expected_fid}）。",
            )

        legal = {a["action"] for a in self._build_available_actions(seat_id)}
        if not isinstance(action, str) or action not in legal:
            return False, self._reject(
                seat_id,
                f"方向 '{action}' 当前无法移动，合法方向：{sorted(legal)}。",
            )

        dir_code, label, _ = DIRECTIONS[action]
        gained = self.board.move(dir_code, add_tile=True)
        self.score += gained
        self.turn_num += 1

        if self.board.won():
            self.status = "finished"
            self.winner = seat_id
            self.active_seat = None
            return True, {
                seat_id: self.build_frame(
                    seat_id=seat_id,
                    events=[
                        {
                            "urgency": "interrupt",
                            "trust": "system",
                            "text": (
                                f"恭喜通关！你执行了{label}（+{gained}分），"
                                f"成功合成 {self.goal}！最终分数：{self.score}。"
                            ),
                        }
                    ],
                    last_action={"ok": True, "msg": f"{label} (+{gained}分)，已通关"},
                )
            }

        if not self.board.canMove():
            self.status = "finished"
            self.winner = None
            self.active_seat = None
            return True, {
                seat_id: self.build_frame(
                    seat_id=seat_id,
                    events=[
                        {
                            "urgency": "interrupt",
                            "trust": "system",
                            "text": (
                                f"游戏结束！执行{label}（+{gained}分）后棋盘已无路可走。"
                                f"最终分数：{self.score}，最大方块：{self._max_tile()}。"
                            ),
                        }
                    ],
                    last_action={"ok": True, "msg": f"{label} (+{gained}分)，棋盘已满结束"},
                )
            }

        return True, {
            seat_id: self.build_frame(
                seat_id=seat_id,
                events=[
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"已{label}（+{gained}分）。{self._board_brief()}",
                    }
                ],
                last_action={"ok": True, "msg": f"{label} (+{gained}分)"},
            )
        }
