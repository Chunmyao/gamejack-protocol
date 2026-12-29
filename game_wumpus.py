"""GameJack v0.2 — 5x5 Blind Dungeon (Hunt the Wumpus) Reference Game.

A coordinate-free, sensory-first spatial exploration stress test for the
GameJack v0.2 protocol. Exposes ZERO map coordinates, grids, or RNG seeds
in any in-game `semantic_frame`.
"""

from __future__ import annotations

import random
import secrets
from collections import deque
from typing import Any

PROTOCOL_VERSION = "0.2"

DIRECTIONS: dict[str, tuple[int, int]] = {
    "north": (-1, 0),
    "east": (0, 1),
    "south": (1, 0),
    "west": (0, -1),
}

DIRECTION_LABELS: dict[str, str] = {
    "north": "北",
    "east": "东",
    "south": "南",
    "west": "西",
}

OPPOSITE: dict[str, str] = {
    "north": "south",
    "south": "north",
    "east": "west",
    "west": "east",
}

ORDERED_DIRS: tuple[str, ...] = ("north", "east", "south", "west")

SENSE_SHORT_ZH: dict[str, str] = {
    "breeze": "微风",
    "stench": "恶臭",
    "glitter": "金光",
    "entry_draft": "入口气流",
}

WORLD_LABELS: dict[str, str] = {
    "turn": "当前步数",
    "exits": "可用通道",
    "blocked_walls": "石壁方位",
    "senses": "当前感官",
    "at_entrance": "是否在入口",
    "wumpus_alive": "乌姆帕斯存活",
    "trail_from": "来路方向",
    "last_move": "上一步操作",
    "max_steps": "步数上限",
    "outcome": "探险结局",
    "steps": "已走步数",
    "visited_chambers": "已探洞穴数",
    "has_gold": "已持有黄金",
    "arrows": "剩余箭矢",
    "north": "北",
    "east": "东",
    "south": "南",
    "west": "西",
    "breeze": "微风（附近有坑）",
    "stench": "恶臭（附近有怪）",
    "glitter": "金光（脚下有黄金）",
    "entry_draft": "入口气流",
    "escaped_with_gold": "携黄金成功逃脱",
    "fell_into_pit": "坠入无底坑",
    "eaten_by_wumpus": "被乌姆帕斯吞噬",
    "out_of_steps": "步数耗尽",
    "move": "移动",
    "shoot": "射箭",
    "grab": "拾取黄金",
    "climb": "爬出地牢",
}

SENSE_TEXT: dict[str, str] = {
    "breeze": "感觉到阵阵阴冷的微风（相邻洞穴可能有无底坑）。",
    "stench": "闻到一股刺鼻的恶臭（相邻洞穴潜伏着乌姆帕斯）。",
    "glitter": "脚下传来耀眼的金光（黄金就在当前洞穴！）。",
    "entry_draft": "头顶有出口的微光与气流（这里就是地牢入口）。",
}


class WumpusDungeonGame:
    """Pure, coordinate-free 5x5 Hunt the Wumpus dungeon implementing GJ v0.2."""

    protocol_version: str = PROTOCOL_VERSION
    max_players: int = 1
    rules_summary: str = (
        "5×5 盲玩地牢《猎杀乌姆帕斯》：你置身漆黑洞穴中，没有地图坐标，只能靠感官线索探索。"
        "地牢内有 1 只乌姆帕斯、3 个无底坑和 1 堆黄金；你携带 1 支箭。"
        "感官线索：breeze(微风=附近有坑)、stench(恶臭=附近有怪)、glitter(金光=脚下有黄金)、"
        "entry_draft(气流=处于入口)。目标：找到黄金后执行 grab，再返回入口执行 climb 爬出地牢获胜。"
        "也可用 shoot 朝某方向射出唯一的箭（直线飞行至撞墙或命中怪物）。"
    )

    def __init__(
        self,
        seed: int | None = None,
        size: int = 5,
        num_pits: int = 3,
        max_steps: int = 60,
    ) -> None:
        if size < 3:
            raise ValueError("Dungeon size must be >= 3")
        self._seed: int = seed if seed is not None else secrets.randbelow(10**9)
        self.size = size
        self.num_pits = num_pits
        self.max_steps = max_steps

        self._entrance: tuple[int, int] = (size - 1, 0)
        self._pos: tuple[int, int] = self._entrance
        self._pits: set[tuple[int, int]] = set()
        self._wumpus: tuple[int, int] = (0, size - 1)
        self._gold: tuple[int, int] = (0, 0)
        self._visited: set[tuple[int, int]] = {self._entrance}

        self._generate_layout()

        self.status: str = "waiting"  # waiting | playing | finished
        self.players: dict[str, dict[str, Any]] = {}
        self.active_seat: str | None = None
        self.winner: str | None = None
        self.outcome: str | None = None
        self.arrows: int = 1
        self.has_gold: bool = False
        self.wumpus_alive: bool = True
        self.steps: int = 0
        self.trail_from: str | None = None
        self.last_move: str | None = None
        self.frame_ids: dict[str, int] = {}
        self._history: list[dict[str, Any]] = []

    def _in_bounds(self, r: int, c: int) -> bool:
        return 0 <= r < self.size and 0 <= c < self.size

    def _neighbors(self, cell: tuple[int, int]) -> list[tuple[str, tuple[int, int]]]:
        r, c = cell
        out: list[tuple[str, tuple[int, int]]] = []
        for d in ORDERED_DIRS:
            dr, dc = DIRECTIONS[d]
            nr, nc = r + dr, c + dc
            if self._in_bounds(nr, nc):
                out.append((d, (nr, nc)))
        return out

    def _is_reachable(self, target: tuple[int, int], blocked: set[tuple[int, int]]) -> bool:
        if target in blocked or self._entrance in blocked:
            return False
        queue: deque[tuple[int, int]] = deque([self._entrance])
        seen: set[tuple[int, int]] = {self._entrance}
        while queue:
            cur = queue.popleft()
            if cur == target:
                return True
            for _d, nxt in self._neighbors(cur):
                if nxt not in seen and nxt not in blocked:
                    seen.add(nxt)
                    queue.append(nxt)
        return False

    def _generate_layout(self) -> None:
        rng = random.Random(self._seed)
        all_cells = [(r, c) for r in range(self.size) for c in range(self.size)]
        safe_zone = {self._entrance} | {n for _d, n in self._neighbors(self._entrance)}
        hazard_candidates = [cell for cell in all_cells if cell not in safe_zone]
        gold_candidates = [cell for cell in all_cells if cell != self._entrance]

        if len(hazard_candidates) < self.num_pits + 1:
            raise ValueError("Board too small for requested pits and Wumpus")

        for _ in range(500):
            chosen_hazards = rng.sample(hazard_candidates, self.num_pits + 1)
            pits = set(chosen_hazards[: self.num_pits])
            wumpus = chosen_hazards[-1]
            occupied = pits | {wumpus}
            valid_gold = [cell for cell in gold_candidates if cell not in occupied]
            if not valid_gold:
                continue
            gold = rng.choice(valid_gold)
            if self._is_reachable(gold, occupied):
                self._pits = pits
                self._wumpus = wumpus
                self._gold = gold
                return
        raise RuntimeError("Failed to generate reachable dungeon layout")

    @property
    def is_full(self) -> bool:
        return len(self.players) >= self.max_players

    def add_player(self, name: str) -> str:
        if self.is_full:
            raise ValueError("房间已满（单人地牢最多 1 人）")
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
        self.winner = None
        self.outcome = None
        self.arrows = 1
        self.has_gold = False
        self.wumpus_alive = True
        self.steps = 0
        self.trail_from = None
        self.last_move = None
        self._pos = self._entrance
        self._visited = {self._entrance}
        self._history = []

        events = [
            {
                "urgency": "normal",
                "trust": "system",
                "text": "你踏入了漆黑的 5×5 地牢。没有地图坐标，请依靠感官线索探索并带黄金逃离。",
            },
            {
                "urgency": "interrupt",
                "trust": "system",
                "text": f"轮到你行动。{self._sense_sentence()}",
                "data": {"senses": self._current_senses(), "exits": self._current_exits()},
            },
        ]
        return {"player_1": self.build_frame("player_1", events=events, increment_frame=True)}

    def _current_exits(self) -> list[str]:
        return [d for d, _cell in self._neighbors(self._pos)]

    def _current_blocked_walls(self) -> list[str]:
        exits = set(self._current_exits())
        return [d for d in ORDERED_DIRS if d not in exits]

    def _current_senses(self) -> list[str]:
        senses: list[str] = []
        neighbor_cells = {cell for _d, cell in self._neighbors(self._pos)}
        if neighbor_cells & self._pits:
            senses.append("breeze")
        if self.wumpus_alive and self._wumpus in neighbor_cells:
            senses.append("stench")
        if self._pos == self._gold and not self.has_gold:
            senses.append("glitter")
        if self._pos == self._entrance:
            senses.append("entry_draft")
        return senses

    def _sense_sentence(self) -> str:
        exits = self._current_exits()
        exit_zh = "、".join(f"{DIRECTION_LABELS[d]}({d})" for d in exits)
        senses = self._current_senses()
        if senses:
            sense_desc = " ".join(SENSE_TEXT[s] for s in senses)
        else:
            sense_desc = "四周寂静无声，没有任何异常气息。"
        trail_txt = f" 你刚从{DIRECTION_LABELS[self.trail_from]}侧({self.trail_from})走来。" if self.trail_from else ""
        return f"可用通道：{exit_zh}。{trail_txt} 感官：{sense_desc}"

    def _build_available_actions(self, seat_id: str) -> list[dict[str, Any]]:
        if self.status != "playing" or self.active_seat != seat_id:
            return []
        exits = self._current_exits()
        actions: list[dict[str, Any]] = [
            {
                "action": "move",
                "label": "探索移动",
                "desc": "沿当前洞穴的一条可用通道移动一格",
                "params": {
                    "direction": {
                        "type": "enum",
                        "values": exits,
                    }
                },
            }
        ]
        if self.arrows > 0:
            actions.append(
                {
                    "action": "shoot",
                    "label": "朝通道射箭",
                    "desc": "向选定方向射出唯一的箭，沿直线飞到撞墙或命中乌姆帕斯",
                    "params": {
                        "direction": {
                            "type": "enum",
                            "values": exits,
                        }
                    },
                }
            )
        if self._pos == self._gold and not self.has_gold:
            actions.append(
                {
                    "action": "grab",
                    "label": "拾取黄金",
                    "desc": "捡起脚下发光的黄金",
                    "params": {},
                }
            )
        if self._pos == self._entrance and self.has_gold:
            actions.append(
                {
                    "action": "climb",
                    "label": "爬出地牢获胜",
                    "desc": "带着黄金从入口爬出地牢，赢得胜利",
                    "params": {},
                }
            )
        return actions

    def _build_summary_text(self) -> str:
        if self.status == "finished":
            outcome_map = {
                "escaped_with_gold": "成功携黄金逃出地牢！",
                "fell_into_pit": "坠入无底坑，探险失败。",
                "eaten_by_wumpus": "被乌姆帕斯吞噬，探险失败。",
                "out_of_steps": "步数耗尽，困死地牢。",
            }
            desc = outcome_map.get(self.outcome or "", "对局已结束。")
            return f"探险结束 | {desc} | 步数: {self.steps}/{self.max_steps}"
        exits = "/".join(DIRECTION_LABELS[d] for d in self._current_exits())
        senses = "/".join(SENSE_SHORT_ZH[s] for s in self._current_senses()) or "平静"
        gold_txt = "已持有" if self.has_gold else "未找到"
        return (
            f"第 {self.steps}/{self.max_steps} 步 | 箭矢: {self.arrows} | 黄金: {gold_txt} | "
            f"已探洞穴: {len(self._visited)} | 通道: {exits} | 感官: {senses}"
        )

    def build_frame(
        self,
        seat_id: str,
        events: list[dict[str, Any]],
        increment_frame: bool = True,
    ) -> dict[str, Any]:
        if increment_frame:
            self.frame_ids[seat_id] = self.frame_ids.get(seat_id, 0) + 1
        frame_id = self.frame_ids.get(seat_id, 0)

        exits = self._current_exits()
        blocked_walls = self._current_blocked_walls()
        senses = self._current_senses()
        available_actions = self._build_available_actions(seat_id)

        return {
            "type": "semantic_frame",
            "protocol": PROTOCOL_VERSION,
            "frame_id": frame_id,
            "summary_text": self._build_summary_text(),
            "self": {
                "id": seat_id,
                "private": {
                    "has_gold": self.has_gold,
                    "arrows": self.arrows,
                },
                "public": {
                    "steps": self.steps,
                    "visited_chambers": len(self._visited),
                },
            },
            "world": {
                "status": self.status,
                "turn": self.steps,
                "active_seat": self.active_seat,
                "winner": self.winner,
                "outcome": self.outcome,
                "exits": exits,
                "blocked_walls": blocked_walls,
                "senses": senses,
                "at_entrance": self._pos == self._entrance,
                "wumpus_alive": self.wumpus_alive,
                "trail_from": self.trail_from,
                "last_move": self.last_move,
                "max_steps": self.max_steps,
                "labels": WORLD_LABELS,
                "opponents": [],
            },
            "events": events,
            "available_actions": available_actions,
        }

    def build_waiting_frame(self, seat_id: str) -> dict[str, Any]:
        return self.build_frame(
            seat_id=seat_id,
            events=[
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": "已入座，正在生成盲玩地牢...",
                }
            ],
            increment_frame=True,
        )

    def build_snapshot_frame(self, seat_id: str) -> dict[str, Any]:
        """Return a reconnect snapshot preserving the current frame_id."""
        events = [
            {
                "urgency": "interrupt" if self.status == "playing" else "normal",
                "trust": "system",
                "text": (
                    f"已重新连接，当前状态快照。{self._sense_sentence()}"
                    if self.status == "playing"
                    else self._build_summary_text()
                ),
            }
        ]
        return self.build_frame(seat_id=seat_id, events=events, increment_frame=False)

    def apply_action_v2(
        self,
        seat_id: str,
        frame_id: Any,
        action: Any,
        params: Any,
    ) -> tuple[bool, str | None, str, dict[str, dict[str, Any]]]:
        """Validate and execute one action using exact GJ v0.2 error codes."""
        if seat_id not in self.players:
            return False, "seat_invalid", f"Unknown seat: {seat_id}", {}

        if self.status != "playing" or self.active_seat != seat_id:
            return False, "not_your_turn", "Not this seat's turn (game not active or finished).", {}

        expected_fid = self.frame_ids.get(seat_id, 0)
        if not isinstance(frame_id, int) or isinstance(frame_id, bool):
            return False, "invalid_params", "Field 'frame_id' must be an integer.", {}
        if frame_id != expected_fid:
            return False, "stale_frame", f"Expected frame_id {expected_fid}, got {frame_id}", {}

        legal_actions = {a["action"] for a in self._build_available_actions(seat_id)}
        if not isinstance(action, str) or action not in legal_actions:
            return (
                False,
                "illegal_action",
                f"Action '{action}' is not in available_actions: {sorted(legal_actions)}",
                {},
            )

        if not isinstance(params, dict):
            return False, "invalid_params", "params must be a JSON object.", {}

        exits = self._current_exits()

        if action == "move":
            direction = params.get("direction")
            if not isinstance(direction, str) or direction not in exits:
                return (
                    False,
                    "invalid_params",
                    f"Invalid direction '{direction}'. Legal exits: {exits}",
                    {},
                )
            dr, dc = DIRECTIONS[direction]
            nr, nc = self._pos[0] + dr, self._pos[1] + dc
            self._pos = (nr, nc)
            self.trail_from = OPPOSITE[direction]
            self.last_move = f"move {direction}"
            self.steps += 1
            self._visited.add(self._pos)
            self._history.append(
                {
                    "step": self.steps,
                    "seat_id": seat_id,
                    "action": "move",
                    "params": {"direction": direction},
                    "senses": self._current_senses(),
                    "pos_after": [nr, nc],
                }
            )

            if self._pos in self._pits:
                self.status = "finished"
                self.winner = None
                self.active_seat = None
                self.outcome = "fell_into_pit"
                events = [
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你向{DIRECTION_LABELS[direction]}走了一步，脚下忽然一空，坠入了无底坑！探险结束。",
                        "data": {"outcome": self.outcome},
                    }
                ]
            elif self.wumpus_alive and self._pos == self._wumpus:
                self.status = "finished"
                self.winner = None
                self.active_seat = None
                self.outcome = "eaten_by_wumpus"
                events = [
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你向{DIRECTION_LABELS[direction]}走了一步，黑暗中乌姆帕斯扑了出来！探险结束。",
                        "data": {"outcome": self.outcome},
                    }
                ]
            elif self.steps >= self.max_steps:
                self.status = "finished"
                self.winner = None
                self.active_seat = None
                self.outcome = "out_of_steps"
                events = [
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你已耗尽全部 {self.max_steps} 步体力，未能逃出地牢。",
                        "data": {"outcome": self.outcome},
                    }
                ]
            else:
                events = [
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你向{DIRECTION_LABELS[direction]}移动了一格。{self._sense_sentence()}",
                        "data": {"senses": self._current_senses(), "exits": self._current_exits()},
                    }
                ]
            return True, None, "", {seat_id: self.build_frame(seat_id, events=events, increment_frame=True)}

        if action == "shoot":
            direction = params.get("direction")
            if not isinstance(direction, str) or direction not in exits:
                return (
                    False,
                    "invalid_params",
                    f"Invalid direction '{direction}'. Legal exits: {exits}",
                    {},
                )
            dr, dc = DIRECTIONS[direction]
            self.arrows = 0
            self.steps += 1
            self.last_move = f"shoot {direction}"
            hit = False
            r, c = self._pos
            while True:
                r += dr
                c += dc
                if not self._in_bounds(r, c):
                    break
                if self.wumpus_alive and (r, c) == self._wumpus:
                    self.wumpus_alive = False
                    hit = True
                    break

            self._history.append(
                {
                    "step": self.steps,
                    "seat_id": seat_id,
                    "action": "shoot",
                    "params": {"direction": direction},
                    "scream": hit,
                }
            )
            if hit:
                events = [
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你朝{DIRECTION_LABELS[direction]}射出唯一的箭！地牢深处传来凄厉惨叫——乌姆帕斯已被击杀！{self._sense_sentence()}",
                        "data": {"scream": True},
                    }
                ]
            else:
                events = [
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你朝{DIRECTION_LABELS[direction]}射出唯一的箭，只听到清脆撞墙声，未命中目标。{self._sense_sentence()}",
                        "data": {"scream": False},
                    }
                ]
            if self.steps >= self.max_steps:
                self.status = "finished"
                self.winner = None
                self.active_seat = None
                self.outcome = "out_of_steps"
                events.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你已耗尽全部 {self.max_steps} 步体力，未能逃出地牢。",
                        "data": {"outcome": self.outcome},
                    }
                )
            return True, None, "", {seat_id: self.build_frame(seat_id, events=events, increment_frame=True)}

        if action == "grab":
            self.has_gold = True
            self.steps += 1
            self.last_move = "grab"
            self._history.append(
                {
                    "step": self.steps,
                    "seat_id": seat_id,
                    "action": "grab",
                    "params": {},
                }
            )
            events = [
                {
                    "urgency": "interrupt",
                    "trust": "system",
                    "text": f"你成功拾取了黄金！现在必须摸黑返回地牢入口并爬出逃生。{self._sense_sentence()}",
                    "data": {"has_gold": True},
                }
            ]
            if self.steps >= self.max_steps:
                self.status = "finished"
                self.winner = None
                self.active_seat = None
                self.outcome = "out_of_steps"
                events.append(
                    {
                        "urgency": "interrupt",
                        "trust": "system",
                        "text": f"你已耗尽全部 {self.max_steps} 步体力，未能逃出地牢。",
                        "data": {"outcome": self.outcome},
                    }
                )
            return True, None, "", {seat_id: self.build_frame(seat_id, events=events, increment_frame=True)}

        # action == "climb"
        self.status = "finished"
        self.winner = seat_id
        self.active_seat = None
        self.outcome = "escaped_with_gold"
        self.steps += 1
        self.last_move = "climb"
        self._history.append(
            {
                "step": self.steps,
                "seat_id": seat_id,
                "action": "climb",
                "params": {},
                "outcome": self.outcome,
            }
        )
        events = [
            {
                "urgency": "interrupt",
                "trust": "system",
                "text": f"恭喜！你带着黄金成功从入口爬出地牢！总步数：{self.steps}。",
                "data": {"outcome": self.outcome},
            }
        ]
        return True, None, "", {seat_id: self.build_frame(seat_id, events=events, increment_frame=True)}

    def build_god_view(self) -> dict[str, Any]:
        """Full map view strictly for omniscient spectators or post-game replay. NEVER includes seed."""
        return {
            "size": self.size,
            "entrance": [self._entrance[0], self._entrance[1]],
            "player_pos": [self._pos[0], self._pos[1]],
            "pits": [[r, c] for r, c in sorted(self._pits)],
            "wumpus": [self._wumpus[0], self._wumpus[1]],
            "wumpus_alive": self.wumpus_alive,
            "gold": [self._gold[0], self._gold[1]],
            "has_gold": self.has_gold,
            "labels": {
                "entrance": "入口",
                "player_pos": "玩家",
                "pits": "无底坑",
                "wumpus": "乌姆帕斯",
                "gold": "黄金",
                "wumpus_alive": "乌姆帕斯存活",
                "has_gold": "已持有黄金",
            },
        }

    def export_replay(self) -> dict[str, Any]:
        """Export post-game omniscient replay including RNG seed. Forbidden while active."""
        if self.status != "finished":
            raise PermissionError("Replay cannot be exported while match is in progress.")
        return {
            "protocol": PROTOCOL_VERSION,
            "seed": self._seed,
            "map": self.build_god_view(),
            "outcome": self.outcome,
            "winner": self.winner,
            "steps": self.steps,
            "history": list(self._history),
        }
