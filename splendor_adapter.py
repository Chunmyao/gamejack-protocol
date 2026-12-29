"""GameJack v0.2 Adapter for the open-source MIT `Srivar-Burla/splendor` engine.

Zero Splendor rules are rewritten here: all deck shuffling, token banks,
card affordability, noble checks, and victory scoring come directly from
`third_party/splendor/game.py` (unmodified upstream).

This adapter exercises GJ v0.2 under high-density board state, compound
`string[]` actions (`take3` with `unique_items`), multiplayer blind-reserve
privacy isolation, and post-game replay anti-leak boundaries.
"""

from __future__ import annotations

import importlib.util
import random
import secrets
import sys
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "0.2"
SPLENDOR_DIR = Path(__file__).resolve().parent / "third_party" / "splendor"


def _load_upstream_splendor() -> tuple[Any, Any, Any, Any, list[str]]:
    """Load unmodified `data.py` and `game.py` from `third_party/splendor`."""
    if not SPLENDOR_DIR.is_dir():
        raise RuntimeError(
            f"Upstream Splendor repo not found at {SPLENDOR_DIR}. "
            "Clone Srivar-Burla/splendor into third_party/splendor."
        )
    sp_str = str(SPLENDOR_DIR)
    if sp_str not in sys.path:
        sys.path.insert(0, sp_str)

    data_mod = sys.modules.get("data")
    if data_mod is None or getattr(data_mod, "__file__", "").find("third_party/splendor") == -1:
        data_spec = importlib.util.spec_from_file_location("data", SPLENDOR_DIR / "data.py")
        assert data_spec and data_spec.loader
        data_mod = importlib.util.module_from_spec(data_spec)
        sys.modules["data"] = data_mod
        data_spec.loader.exec_module(data_mod)

    game_spec = importlib.util.spec_from_file_location(
        "_gj_upstream_splendor_game", SPLENDOR_DIR / "game.py"
    )
    assert game_spec and game_spec.loader
    game_mod = importlib.util.module_from_spec(game_spec)
    game_spec.loader.exec_module(game_mod)

    return (
        game_mod.Game,
        game_mod.GameError,
        data_mod.CARD_BY_ID,
        data_mod.NOBLE_BY_ID,
        list(data_mod.COLORS),
    )


COLOR_ZH: dict[str, str] = {
    "diamond": "白钻",
    "sapphire": "蓝宝",
    "emerald": "绿翠",
    "ruby": "红宝",
    "onyx": "黑曜",
    "gold": "黄金",
}

WORLD_LABELS: dict[str, str] = {
    "turn": "当前回合",
    "final_round": "最终轮",
    "bank": "宝石银行",
    "board": "桌面发展卡",
    "decks": "牌堆余量",
    "nobles": "在场贵族",
    "pending_noble": "待选贵族",
    "points": "声望分",
    "tokens": "持有宝石",
    "bonuses": "永久折扣",
    "card_count": "已购卡牌",
    "reserved_count": "预留卡数",
    "reserved_cards": "暗留卡牌（仅自己可见）",
    "diamond": "白钻",
    "sapphire": "蓝宝",
    "emerald": "绿翠",
    "ruby": "红宝",
    "onyx": "黑曜",
    "gold": "黄金",
    "take3": "拿取异色宝石",
    "take2": "拿取同色双倍宝石",
    "buy": "购买发展卡",
    "reserve_board": "明牌预留",
    "reserve_deck": "牌堆暗留",
    "choose_noble": "选择贵族",
    "pass": "跳过",
}


def _compact_card(card: dict[str, Any] | None) -> dict[str, Any] | None:
    if card is None:
        return None
    cost = {c: n for c, n in (card.get("cost") or {}).items() if n > 0}
    return {
        "id": card["id"],
        "tier": card["tier"],
        "bonus": card["bonus"],
        "points": card["points"],
        "cost": cost,
    }


def _compact_noble(noble: dict[str, Any]) -> dict[str, Any]:
    req = {c: n for c, n in (noble.get("requirement") or {}).items() if n > 0}
    return {
        "id": noble["id"],
        "name": noble.get("name", f"noble_{noble['id']}"),
        "points": noble["points"],
        "requirement": req,
    }


class SplendorGameAdapter:
    """Thin GJ v0.2 protocol adapter wrapping unmodified `Srivar-Burla/splendor`."""

    protocol_version: str = PROTOCOL_VERSION
    rules_summary: str = (
        "《璀璨宝石》（底层引擎：开源 Srivar-Burla/splendor）："
        "收集宝石筹码购买 1/2/3 级发展卡获得永久颜色折扣与声望分，满足贵族条件自动/自选获 3 分。"
        "每回合选一：take3（拿 1~3 颗不同颜色宝石）、take2（银行某色 >=4 时拿 2 颗同色）、"
        "buy（购买桌面或自己预留的卡）、reserve_board（明留桌面卡并得黄金）、"
        "reserve_deck（从牌堆顶暗留 1 张并得黄金，对手不可见该卡详情）。"
        "上限：每人最多 10 枚筹码、3 张预留卡。任意玩家达到 15 分触发最终轮结算。"
    )

    def __init__(
        self,
        num_players: int = 2,
        seed: int | None = None,
        max_turns: int = 200,
    ) -> None:
        if not (2 <= num_players <= 4):
            raise ValueError("Splendor supports 2 to 4 players")
        (
            self._GameCls,
            self._GameError,
            self._CARD_BY_ID,
            self._NOBLE_BY_ID,
            self._COLORS,
        ) = _load_upstream_splendor()
        self.max_players: int = num_players
        self._seed: int = seed if seed is not None else secrets.randbelow(10**9)
        self.max_turns: int = max_turns

        self.status: str = "waiting"  # waiting | playing | finished
        self.players: dict[str, dict[str, Any]] = {}
        self.seat_order: list[str] = []
        self.game: Any | None = None
        self.active_seat: str | None = None
        self.winner: str | None = None
        self.turn_num: int = 0
        self.frame_ids: dict[str, int] = {}
        self._history: list[dict[str, Any]] = []
        self._last_events: list[dict[str, Any]] = []

    @property
    def is_full(self) -> bool:
        return len(self.players) >= self.max_players

    def add_player(self, name: str) -> str:
        if self.is_full:
            raise ValueError(f"房间已满（最多 {self.max_players} 人）")
        seat_idx = len(self.seat_order) + 1
        seat_id = f"player_{seat_idx}"
        clean_name = (name or seat_id).strip()[:32] or seat_id
        self.players[seat_id] = {"seat_id": seat_id, "name": clean_name}
        self.seat_order.append(seat_id)
        self.frame_ids[seat_id] = 0
        return seat_id

    def _active_seat_id(self) -> str | None:
        if self.game is None or self.status != "playing":
            return None
        if self.game.pending_noble is not None:
            return self.seat_order[self.game.pending_noble["player"]]
        return self.seat_order[self.game.turn]

    def start_game(self) -> dict[str, dict[str, Any]]:
        if not self.is_full:
            raise ValueError("人数不足，无法开局")
        upstream_players = [
            {"id": sid, "name": self.players[sid]["name"]} for sid in self.seat_order
        ]
        self.game = self._GameCls(upstream_players, rng=random.Random(self._seed))
        self.status = "playing"
        self.turn_num = 0
        self.winner = None
        self._history = []
        self.active_seat = self._active_seat_id()

        frames: dict[str, dict[str, Any]] = {}
        for sid in self.seat_order:
            is_turn = sid == self.active_seat
            events = [
                {
                    "urgency": "interrupt" if is_turn else "normal",
                    "trust": "system",
                    "text": (
                        f"《璀璨宝石》对局开始！共 {self.max_players} 名玩家，先由 {self.active_seat} 行动。"
                        + (" 轮到你操作。" if is_turn else "")
                    ),
                }
            ]
            frames[sid] = self.build_frame(sid, events=events, increment_frame=True)
        return frames

    def build_waiting_frame(self, seat_id: str) -> dict[str, Any]:
        need = self.max_players - len(self.seat_order)
        return self.build_frame(
            seat_id=seat_id,
            events=[
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": f"已入座，等待其他玩家加入（还需 {need} 人）。",
                }
            ],
            increment_frame=True,
        )

    def _token_total(self, p: dict[str, Any]) -> int:
        return sum(p["tokens"].values())

    def _build_available_actions(self, seat_id: str) -> list[dict[str, Any]]:
        if self.status != "playing" or self.game is None or self.active_seat != seat_id:
            return []
        idx = self.game.index_of(seat_id)
        p = self.game.players[idx]

        if self.game.pending_noble is not None:
            opts = [str(nid) for nid in self.game.pending_noble["options"]]
            return [
                {
                    "action": "choose_noble",
                    "label": "选择贵族",
                    "desc": "你同时满足多位贵族条件，请选择一位领取 +3 声望",
                    "params": {
                        "noble_id": {"type": "enum", "values": opts},
                    },
                }
            ]

        actions: list[dict[str, Any]] = []
        held = self._token_total(p)
        room = 10 - held

        # 1. Compound string[] action: take 1..3 distinct gem colors
        avail_colors = [c for c in self._COLORS if self.game.bank[c] >= 1]
        if room >= 1 and avail_colors:
            max_take = min(3, room, len(avail_colors))
            actions.append(
                {
                    "action": "take3",
                    "label": "拿取异色宝石",
                    "desc": f"从银行拿取 1~{max_take} 颗不同颜色的宝石（不可重复选色，总筹码上限 10）",
                    "params": {
                        "colors": {
                            "type": "string[]",
                            "min_items": 1,
                            "max_items": max_take,
                            "values": avail_colors,
                            "unique_items": True,
                        }
                    },
                }
            )

        # 2. take2 (bank >= 4)
        avail2 = [c for c in self._COLORS if self.game.bank[c] >= 4]
        if room >= 2 and avail2:
            actions.append(
                {
                    "action": "take2",
                    "label": "拿取同色双倍宝石",
                    "desc": "银行某色余量 >=4 时，一次性拿取 2 颗该色宝石",
                    "params": {
                        "color": {"type": "enum", "values": avail2},
                    },
                }
            )

        # 3. buy (visible board + own reserved)
        visible_board_ids: list[int] = [
            cid
            for t in (1, 2, 3)
            for cid in self.game.board[t]
            if cid is not None
        ]
        candidate_buy_ids = list(visible_board_ids) + list(p["reserved"])
        affordable_ids = [
            str(cid)
            for cid in candidate_buy_ids
            if self.game._payment(p, self._CARD_BY_ID[cid]["cost"]) is not None
        ]
        if affordable_ids:
            actions.append(
                {
                    "action": "buy",
                    "label": "购买发展卡",
                    "desc": "购买桌面可见或自己预留的发展卡（可自动使用折扣与黄金抵扣）",
                    "params": {
                        "card_id": {"type": "enum", "values": affordable_ids},
                    },
                }
            )

        # 4. reserve_board / reserve_deck
        if len(p["reserved"]) < 3:
            if visible_board_ids:
                actions.append(
                    {
                        "action": "reserve_board",
                        "label": "明牌预留",
                        "desc": "预留桌面上一张发展卡（若银行有黄金且未达 10 枚上限，额外得 1 枚黄金）",
                        "params": {
                            "card_id": {
                                "type": "enum",
                                "values": [str(cid) for cid in visible_board_ids],
                            },
                        },
                    }
                )
            non_empty_tiers = [str(t) for t in (1, 2, 3) if self.game.decks[t]]
            if non_empty_tiers:
                actions.append(
                    {
                        "action": "reserve_deck",
                        "label": "牌堆暗留",
                        "desc": "从指定等级牌堆顶暗留 1 张卡（仅自己可见该卡详情），并尽量获得 1 枚黄金",
                        "params": {
                            "tier": {"type": "enum", "values": non_empty_tiers},
                        },
                    }
                )

        # 5. pass (only when no legal moves exist)
        if not actions or not self.game.has_legal_move(idx):
            actions.append(
                {
                    "action": "pass",
                    "label": "跳过",
                    "desc": "无可执行动作时跳过本回合",
                    "params": {},
                }
            )

        return actions

    def _build_public_player(self, p: dict[str, Any], idx: int) -> dict[str, Any]:
        assert self.game is not None
        return {
            "id": p["id"],
            "name": p["name"],
            "points": self.game.points(idx),
            "tokens": dict(p["tokens"]),
            "bonuses": dict(p["bonuses"]),
            "card_count": len(p["cards"]),
            "reserved_count": len(p["reserved"]),
            "nobles": [n_id for n_id in p["nobles"]],
        }

    def _build_summary_text(self, seat_id: str) -> str:
        if self.game is None:
            return f"《璀璨宝石》等待开局 ({len(self.seat_order)}/{self.max_players})"
        scores_str = " / ".join(
            f"{p['id']}:{self.game.points(i)}分" for i, p in enumerate(self.game.players)
        )
        if self.status == "finished":
            return f"《璀璨宝石》结束 | 胜者: {self.winner or '平局'} | {scores_str} | 总回合: {self.turn_num}"
        turn_hint = "轮到你行动" if self.active_seat == seat_id else f"等待 {self.active_seat}"
        return f"《璀璨宝石》第 {self.turn_num} 回合 | {scores_str} | {turn_hint}"

    def build_frame(
        self,
        seat_id: str,
        events: list[dict[str, Any]],
        increment_frame: bool = True,
    ) -> dict[str, Any]:
        if increment_frame:
            self.frame_ids[seat_id] = self.frame_ids.get(seat_id, 0) + 1
        frame_id = self.frame_ids.get(seat_id, 0)

        if self.game is None:
            return {
                "type": "semantic_frame",
                "protocol": PROTOCOL_VERSION,
                "frame_id": frame_id,
                "summary_text": self._build_summary_text(seat_id),
                "self": {"id": seat_id, "private": {}, "public": {}},
                "world": {
                    "status": self.status,
                    "turn": 0,
                    "active_seat": None,
                    "winner": None,
                    "opponents": [],
                    "labels": WORLD_LABELS,
                },
                "events": events,
                "available_actions": [],
            }

        idx = self.game.index_of(seat_id)
        me = self.game.players[idx]
        # STRICT PRIVACY: ONLY this seat's own reserved_cards enter self.private
        self_private = {
            "reserved_cards": [
                _compact_card(self._CARD_BY_ID[cid]) for cid in me["reserved"]
            ]
        }
        self_public = self._build_public_player(me, idx)
        self_public.pop("id", None)
        self_public.pop("name", None)

        opponents = [
            self._build_public_player(p, i)
            for i, p in enumerate(self.game.players)
            if p["id"] != seat_id
        ]

        world: dict[str, Any] = {
            "status": self.status,
            "turn": self.turn_num,
            "active_seat": self.active_seat,
            "winner": self.winner,
            "final_round": bool(self.game.final_round),
            "bank": dict(self.game.bank),
            "board": {
                str(t): [_compact_card(self._CARD_BY_ID[cid]) if cid is not None else None for cid in self.game.board[t]]
                for t in (1, 2, 3)
            },
            "decks": {str(t): len(self.game.decks[t]) for t in (1, 2, 3)},
            "nobles": [_compact_noble(self._NOBLE_BY_ID[nid]) for nid in self.game.nobles],
            "opponents": opponents,
            "labels": WORLD_LABELS,
        }
        if self.game.pending_noble is not None:
            world["pending_noble"] = {
                "seat_id": self.seat_order[self.game.pending_noble["player"]],
                "options": [
                    _compact_noble(self._NOBLE_BY_ID[nid])
                    for nid in self.game.pending_noble["options"]
                ],
            }

        return {
            "type": "semantic_frame",
            "protocol": PROTOCOL_VERSION,
            "frame_id": frame_id,
            "summary_text": self._build_summary_text(seat_id),
            "self": {
                "id": seat_id,
                "private": self_private,
                "public": self_public,
            },
            "world": world,
            "events": events,
            "available_actions": self._build_available_actions(seat_id),
        }

    def build_snapshot_frame(self, seat_id: str) -> dict[str, Any]:
        """Return reconnect snapshot preserving current frame_id."""
        events = [
            {
                "urgency": "interrupt" if self.active_seat == seat_id else "normal",
                "trust": "system",
                "text": "已重新连接，当前为最新局面快照。",
            }
        ]
        return self.build_frame(seat_id=seat_id, events=events, increment_frame=False)

    def _finish_by_max_turns(self) -> None:
        assert self.game is not None
        rows = [
            {
                "id": p["id"],
                "name": p["name"],
                "points": self.game.points(i),
                "cards": len(p["cards"]),
                "reserved": len(p["reserved"]),
                "nobles": len(p["nobles"]),
            }
            for i, p in enumerate(self.game.players)
        ]
        rows.sort(key=lambda r: (-r["points"], r["cards"], r["reserved"]))
        self.game.scores = rows
        self.game.finished = True
        self.winner = rows[0]["id"]
        self.status = "finished"
        self.active_seat = None

    def apply_action_v2(
        self,
        seat_id: str,
        frame_id: Any,
        action: Any,
        params: Any,
    ) -> tuple[bool, str | None, str, dict[str, dict[str, Any]]]:
        """Validate and execute one action with exact GJ v0.2 error codes."""
        if seat_id not in self.players:
            return False, "seat_invalid", f"Unknown seat: {seat_id}", {}

        if self.status != "playing" or self.game is None or self.active_seat != seat_id:
            return False, "not_your_turn", "Current turn does not belong to this seat.", {}

        expected_fid = self.frame_ids.get(seat_id, 0)
        if not isinstance(frame_id, int) or isinstance(frame_id, bool):
            return False, "invalid_params", "Field 'frame_id' must be an integer.", {}
        if frame_id != expected_fid:
            return False, "stale_frame", f"Expected frame_id {expected_fid}, got {frame_id}", {}

        legal_map = {a["action"]: a for a in self._build_available_actions(seat_id)}
        if not isinstance(action, str) or action not in legal_map:
            return (
                False,
                "illegal_action",
                f"Action '{action}' is not in available_actions: {sorted(legal_map.keys())}",
                {},
            )

        if not isinstance(params, dict):
            return False, "invalid_params", "params must be a JSON object.", {}

        upstream_action: dict[str, Any]
        public_event_text: str

        if action == "take3":
            colors = params.get("colors")
            spec = legal_map["take3"]["params"]["colors"]
            if (
                not isinstance(colors, list)
                or not (spec["min_items"] <= len(colors) <= spec["max_items"])
                or not all(isinstance(c, str) for c in colors)
            ):
                return (
                    False,
                    "invalid_params",
                    f"colors must be an array of {spec['min_items']}..{spec['max_items']} distinct colors.",
                    {},
                )
            if len(set(colors)) != len(colors):
                return False, "invalid_params", "colors must not contain duplicates.", {}
            if any(c not in spec["values"] for c in colors):
                return False, "invalid_params", f"All colors must be in {spec['values']}.", {}
            upstream_action = {"type": "take3", "colors": list(colors)}
            zh_colors = "、".join(COLOR_ZH.get(c, c) for c in colors)
            public_event_text = f"{seat_id} 拿取了宝石：{zh_colors}。"

        elif action == "take2":
            color = params.get("color")
            allowed = legal_map["take2"]["params"]["color"]["values"]
            if not isinstance(color, str) or color not in allowed:
                return False, "invalid_params", f"color must be in {allowed}.", {}
            upstream_action = {"type": "take2", "color": color}
            public_event_text = f"{seat_id} 拿取了 2 颗 {COLOR_ZH.get(color, color)}。"

        elif action == "buy":
            raw_cid = params.get("card_id")
            allowed = legal_map["buy"]["params"]["card_id"]["values"]
            if raw_cid is None or str(raw_cid) not in allowed:
                return False, "invalid_params", f"card_id must be in {allowed}.", {}
            cid_int = int(str(raw_cid))
            upstream_action = {"type": "buy", "card": cid_int}
            c_info = self._CARD_BY_ID[cid_int]
            public_event_text = (
                f"{seat_id} 购买了一张 {c_info['tier']} 级 "
                f"{COLOR_ZH.get(c_info['bonus'], c_info['bonus'])} 发展卡（+{c_info['points']}分）。"
            )

        elif action == "reserve_board":
            raw_cid = params.get("card_id")
            allowed = legal_map["reserve_board"]["params"]["card_id"]["values"]
            if raw_cid is None or str(raw_cid) not in allowed:
                return False, "invalid_params", f"card_id must be in {allowed}.", {}
            cid_int = int(str(raw_cid))
            upstream_action = {"type": "reserve", "card": cid_int}
            public_event_text = f"{seat_id} 明牌预留了桌面发展卡 #{cid_int}。"

        elif action == "reserve_deck":
            raw_tier = params.get("tier")
            allowed = legal_map["reserve_deck"]["params"]["tier"]["values"]
            if raw_tier is None or str(raw_tier) not in allowed:
                return False, "invalid_params", f"tier must be in {allowed}.", {}
            tier_int = int(str(raw_tier))
            upstream_action = {"type": "reserve", "tier": tier_int}
            # PRIVACY-SAFE: never reveal the drawn card ID or bonus in shared event text!
            public_event_text = f"{seat_id} 从 {tier_int} 级牌堆顶暗留了 1 张发展卡。"

        elif action == "choose_noble":
            raw_nid = params.get("noble_id")
            allowed = legal_map["choose_noble"]["params"]["noble_id"]["values"]
            if raw_nid is None or str(raw_nid) not in allowed:
                return False, "invalid_params", f"noble_id must be in {allowed}.", {}
            nid_int = int(str(raw_nid))
            upstream_action = {"type": "choose_noble", "noble": nid_int}
            public_event_text = f"{seat_id} 选择了贵族 #{nid_int}（+3 声望）。"

        else:  # pass
            upstream_action = {"type": "pass"}
            public_event_text = f"{seat_id} 跳过了本回合。"

        idx = self.game.index_of(seat_id)
        try:
            self.game.act(idx, upstream_action)
        except self._GameError as exc:
            return False, "invalid_params", str(exc), {}

        self.turn_num += 1
        self._history.append(
            {
                "turn": self.turn_num,
                "seat_id": seat_id,
                "action": action,
                "params": params,
            }
        )

        if self.game.finished:
            self.status = "finished"
            self.active_seat = None
            winner_info = self.game.winner or {}
            ids = winner_info.get("ids") or []
            self.winner = ids[0] if ids else None
            public_event_text += f" 对局结束，胜者：{self.winner or '平局'}！"
        elif self.turn_num >= self.max_turns:
            self._finish_by_max_turns()
            public_event_text += f" 达到最大回合上限 {self.max_turns}，按当前得分结算，胜者：{self.winner}！"
        else:
            self.active_seat = self._active_seat_id()

        frames: dict[str, dict[str, Any]] = {}
        for sid in self.seat_order:
            is_turn = sid == self.active_seat
            ev_list = [
                {
                    "urgency": "interrupt" if (self.status == "finished" or is_turn) else "normal",
                    "trust": "system",
                    "text": public_event_text + (" 轮到你行动。" if is_turn else ""),
                }
            ]
            frames[sid] = self.build_frame(sid, events=ev_list, increment_frame=True)
        return True, None, "", frames

    def build_god_view(self) -> dict[str, Any]:
        """Full omniscient table state including ALL seats' blind-reserved cards. NEVER includes seed."""
        if self.game is None:
            return {"players": []}
        god_players = []
        for i, p in enumerate(self.game.players):
            row = self._build_public_player(p, i)
            row["reserved_cards"] = [
                _compact_card(self._CARD_BY_ID[cid]) for cid in p["reserved"]
            ]
            god_players.append(row)
        return {
            "bank": dict(self.game.bank),
            "players": god_players,
        }

    def export_replay(self) -> dict[str, Any]:
        """Export post-game omniscient replay including RNG seed. Forbidden while active."""
        if self.status != "finished":
            raise PermissionError("Replay cannot be exported while match is in progress.")
        return {
            "protocol": PROTOCOL_VERSION,
            "game": "splendor",
            "seed": self._seed,
            "winner": self.winner,
            "scores": self.game.scores if self.game is not None else [],
            "turns": self.turn_num,
            "history": list(self._history),
            "final_god_view": self.build_god_view(),
        }
