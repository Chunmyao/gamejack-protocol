"""2048 game engine with GameJack AX-compliant GJ API (In + Out + haptics)."""

from __future__ import annotations

from collections import Counter
import copy
from dataclasses import dataclass
import random
from typing import Any, Literal

from gamejack import ActorSpec, GJHostProtocol

DIRECTIONS: tuple[str, ...] = ("up", "down", "left", "right")

_DIRECTION_DESC: dict[str, str] = {
    "up": "向上滑动所有方块并合并相邻相同数字。",
    "down": "向下滑动所有方块并合并相邻相同数字。",
    "left": "向左滑动所有方块并合并相邻相同数字。",
    "right": "向右滑动所有方块并合并相邻相同数字。",
}

_EMPTY_PARAMS: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}

ACTION_DEFS_2048: dict[str, dict[str, Any]] = {
    **{
        direction: {
            "kind": "act",
            "strict_seq": True,
            "description": _DIRECTION_DESC[direction],
            "params": dict(_EMPTY_PARAMS),
        }
        for direction in DIRECTIONS
    },
    "restart": {
        "kind": "act",
        "description": "放弃当前对局与分数并清空棋盘重新开始，仅在确认无望或需要开新局时使用。",
        "params": dict(_EMPTY_PARAMS),
    },
    "set_rumble": {
        "kind": "act",
        "description": "开关本地手柄震动反馈。",
        "params": {
            "type": "object",
            "required": ["enabled"],
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true 开启震动，false 关闭震动",
                }
            },
            "additionalProperties": False,
        },
    },
}


@dataclass
class GameSettings:
    """Shared local preferences modifiable by UX menu or authorized assist AX."""

    rumble_enabled: bool = True


def _slide_row_left(row: list[int]) -> tuple[list[int], int]:
    """Slide and merge a single row to the left. Returns (new_row, gained_score)."""
    tiles = [v for v in row if v != 0]
    merged: list[int] = []
    gained = 0
    i = 0
    while i < len(tiles):
        if i + 1 < len(tiles) and tiles[i] == tiles[i + 1]:
            val = tiles[i] * 2
            merged.append(val)
            gained += val
            i += 2
        else:
            merged.append(tiles[i])
            i += 1
    merged.extend([0] * (len(row) - len(merged)))
    return merged, gained


def _slide_board(board: list[list[int]], direction: str) -> tuple[list[list[int]], int, bool]:
    """Apply a 2048 slide direction to a board. Returns (new_board, gained, moved)."""
    size = len(board)
    total_gained = 0
    out = [row[:] for row in board]

    if direction == "left":
        for r in range(size):
            out[r], g = _slide_row_left(out[r])
            total_gained += g
    elif direction == "right":
        for r in range(size):
            rev, g = _slide_row_left(out[r][::-1])
            out[r] = rev[::-1]
            total_gained += g
    elif direction == "up":
        for c in range(size):
            col = [out[r][c] for r in range(size)]
            new_col, g = _slide_row_left(col)
            total_gained += g
            for r in range(size):
                out[r][c] = new_col[r]
    elif direction == "down":
        for c in range(size):
            col = [out[r][c] for r in range(size)][::-1]
            new_col, g = _slide_row_left(col)
            new_col.reverse()
            total_gained += g
            for r in range(size):
                out[r][c] = new_col[r]
    else:
        raise ValueError(f"Unknown direction: {direction!r}")

    moved = out != board
    return out, total_gained, moved


@dataclass
class StepResult:
    ok: bool
    code: str
    phase: str
    game_over: bool
    won: bool
    snapshot: dict[str, Any]


class Board2048:
    """Pure 2048 game engine with zero transport coupling."""

    def __init__(
        self,
        goal: int = 2048,
        size: int = 4,
        seed: int | str | None = 2048,
        *,
        haptic_on_merge: bool = True,
        merge_haptic: tuple[float, float, int] = (0.3, 0.6, 80),
        blocked_haptic: tuple[float, float, int] = (0.15, 0.0, 40),
        allow_settings: bool = False,
        settings: GameSettings | None = None,
    ) -> None:
        self.goal = goal
        self.size = size
        self._haptic_on_merge = haptic_on_merge
        self._merge_haptic = merge_haptic
        self._blocked_haptic = blocked_haptic
        self.allow_settings = allow_settings
        self.settings = settings if settings is not None else GameSettings()
        self.paused: bool = False
        self._menu_focus: dict[str, Any] | None = None
        self.board: list[list[int]] = [[0] * size for _ in range(size)]
        self.score: int = 0
        self.moves: int = 0
        self.won: bool = False
        self.game_over: bool = False
        self._dir_counts: Counter[str] = Counter()
        self._last_move: str | None = None
        self._last_spawn: list[int] | None = None
        self.reset(seed=seed)

    def _empty_cells(self) -> list[tuple[int, int]]:
        return [(r, c) for r in range(self.size) for c in range(self.size) if self.board[r][c] == 0]

    def _spawn_tile(self) -> tuple[int, int, int] | None:
        empties = self._empty_cells()
        if not empties:
            return None
        r, c = self._rng.choice(empties)
        val = 4 if self._rng.random() < 0.1 else 2
        self.board[r][c] = val
        return r, c, val

    def _best_tile(self) -> int:
        return max(cell for row in self.board for cell in row)

    def _has_any_move(self) -> bool:
        return any(_slide_board(self.board, d)[2] for d in DIRECTIONS)

    def valid_directions(self) -> list[str]:
        """Return currently slideable directions (empty when won or game over)."""
        if self.game_over or self.won:
            return []
        return [d for d in DIRECTIONS if _slide_board(self.board, d)[2]]

    def reset(self, seed: int | str | None = None) -> dict[str, Any]:
        self._seed = random.SystemRandom().randint(1, 2**31 - 1) if seed is None else seed
        self._rng = random.Random(self._seed)
        self.board = [[0] * self.size for _ in range(self.size)]
        self.score = 0
        self.moves = 0
        self.won = False
        self.game_over = False
        self.paused = False
        self._menu_focus = None
        self._dir_counts = Counter()
        self._last_move = None
        self._last_spawn = None
        self._spawn_tile()
        self._spawn_tile()
        return self.snapshot()

    @property
    def phase(self) -> str:
        if self.paused:
            return "paused"
        if self.won:
            return "won"
        if self.game_over:
            return "game_over"
        return "playing"

    def snapshot(self) -> dict[str, Any]:
        return {
            "board": [row[:] for row in self.board],
            "score": self.score,
            "best_tile": self._best_tile(),
            "goal": self.goal,
            "moves": self.moves,
            "empty": len(self._empty_cells()),
            "won": self.won,
            "game_over": self.game_over,
            "phase": self.phase,
            "last_move": self._last_move,
            "last_spawn": list(self._last_spawn) if self._last_spawn is not None else None,
            "direction_counts": dict(self._dir_counts),
        }

    def apply(self, action: str) -> StepResult:
        if action == "restart":
            snap = self.reset()
            return StepResult(True, "restarted", self.phase, self.game_over, self.won, snap)

        if action not in DIRECTIONS:
            return StepResult(False, "unknown_action", self.phase, self.game_over, self.won, self.snapshot())

        if self.won:
            return StepResult(False, "won", self.phase, self.game_over, self.won, self.snapshot())

        if self.game_over:
            return StepResult(False, "game_over", self.phase, self.game_over, self.won, self.snapshot())

        new_board, gained, moved = _slide_board(self.board, action)
        if not moved:
            return StepResult(False, "no_effect", self.phase, self.game_over, self.won, self.snapshot())

        self.board = new_board
        self.score += gained
        self.moves += 1
        self._dir_counts[action] += 1
        self._last_move = action

        if self._best_tile() >= self.goal:
            self.won = True
            self._last_spawn = None
        else:
            spawned = self._spawn_tile()
            self._last_spawn = list(spawned) if spawned else None

        if not self._has_any_move():
            self.game_over = True

        return StepResult(True, "ok", self.phase, self.game_over, self.won, self.snapshot())

    # ── GameJack GJ API integration (AX-compliant gate & state) ────────

    def gj_exposed(self) -> tuple[str, list[str]]:
        """Return (exposed_name, allowed_actions) for the current phase."""
        if self.paused:
            return "paused", (["restart", "set_rumble"] if self.allow_settings else [])
        if self.won:
            return "won", (["restart", "set_rumble"] if self.allow_settings else ["restart"])
        if self.game_over:
            return "game_over", (["restart", "set_rumble"] if self.allow_settings else ["restart"])
        actions = [*self.valid_directions(), "restart"]
        if self.allow_settings:
            actions.append("set_rumble")
        return "playing", actions

    def gj_state(self) -> dict[str, Any]:
        """Return concise decision-only state without duplicating `exposed.name`."""
        state: dict[str, Any] = {
            "board": [row[:] for row in self.board],
            "score": self.score,
            "best_tile": self._best_tile(),
            "goal": self.goal,
            "moves": self.moves,
            "empty": len(self._empty_cells()),
            "last_move": self._last_move,
        }
        if self.allow_settings:
            state["settings"] = {"rumble": self.settings.rumble_enabled}
            if self.paused and self._menu_focus is not None:
                state["menu"] = copy.deepcopy(self._menu_focus)
        return state

    def sync_exposed(
        self,
        host: GJHostProtocol,
        actor: str = "player_1",
        *,
        force_advance_seq: bool = False,
    ) -> None:
        """Sync `exposed` gate and advance `current_seq` when a decision step occurred."""
        get_seq = getattr(host, "get_current_seq", None)
        prev_seq = get_seq(actor) if callable(get_seq) else -1
        new_seq = host.set_exposed(actor, *self.gj_exposed())
        if force_advance_seq and new_seq == prev_seq:
            host.advance_seq(actor)

    def _emit_all(self, host: GJHostProtocol, actor: str) -> None:
        st = self.gj_state()
        host.emit_frame(actor, st)
        emit_spec = getattr(host, "emit_spectator_frame", None)
        if callable(emit_spec):
            emit_spec(st, exposed_name=self.gj_exposed()[0])

    def set_paused(
        self,
        host: GJHostProtocol,
        paused: bool,
        actor: str = "player_1",
        *,
        menu_focus: dict[str, Any] | None = None,
    ) -> None:
        """Update pause state, refresh exposure gate, and emit a frame."""
        self.paused = bool(paused)
        self._menu_focus = copy.deepcopy(menu_focus) if (self.paused and menu_focus is not None) else None
        host.set_exposed(actor, *self.gj_exposed())
        self._emit_all(host, actor)

    def update_menu_focus(
        self,
        host: GJHostProtocol,
        menu_focus: dict[str, Any],
        actor: str = "player_1",
    ) -> None:
        """Update paused menu cursor focus; emitted only in `assist` + `paused`."""
        self._menu_focus = copy.deepcopy(menu_focus)
        if self.allow_settings and self.paused:
            self._emit_all(host, actor)

    def restart_authorized(
        self,
        host: GJHostProtocol,
        actor: str = "player_1",
    ) -> None:
        """Authorized human menu reset (bypasses AI `playing` gate restriction)."""
        self.reset()
        self.paused = False
        self.sync_exposed(host, actor, force_advance_seq=True)
        self._emit_all(host, actor)

    def attach_gj(
        self,
        host: GJHostProtocol,
        actor: str = "player_1",
        allowed_backends: Literal["local", "agent", "any"] = "any",
    ) -> None:
        """Register actions, declare actor slot, and set initial exposure gate."""
        host.declare_actors([ActorSpec(actor=actor, allowed_backends=allowed_backends)])
        host.register_actions(ACTION_DEFS_2048)
        name, actions = self.gj_exposed()
        host.set_exposed(actor, name, actions)
        emit_spec = getattr(host, "emit_spectator_frame", None)
        if callable(emit_spec):
            emit_spec(self.gj_state(), exposed_name=name)

    def step_gj(
        self,
        host: GJHostProtocol,
        dt_ms: int = 16,
        actor: str = "player_1",
    ) -> bool:
        """Run one logical game tick against a GameJack Host.

        Emits `ack` before updating `exposed` / advancing `seq`, and emits a
        single coalesced `frame` at the end of the tick.
        """
        host.tick(dt_ms)

        need_frame = False
        for ev in host.poll_actor_events():
            if ev.actor == actor and ev.type in ("joined", "reconnected", "sync_requested"):
                need_frame = True

        for act in host.poll_acts(actor):
            if act.action == "set_rumble":
                enabled = act.params.get("enabled")
                if not isinstance(enabled, bool):
                    host.emit_ack(
                        actor,
                        act.req_id,  # type: ignore[arg-type]
                        ok=False,
                        code="invalid_params",
                        payload={"param_path": "params.enabled", "message": "enabled must be a boolean"},
                    )
                    continue
                self.settings.rumble_enabled = enabled
                if not enabled:
                    host.clear_haptics(actor)
                host.emit_ack(actor, act.req_id, ok=True)  # type: ignore[arg-type]
                need_frame = True
                continue

            prev_score = self.score
            if act.action in DIRECTIONS or act.action == "restart":
                res = self.apply(act.action)
            else:
                host.emit_ack(actor, act.req_id, ok=False, code="unknown_action")  # type: ignore[arg-type]
                continue

            host.emit_ack(
                actor,
                act.req_id,  # type: ignore[arg-type]
                ok=res.ok,
                code=None if res.ok else res.code,
            )

            # UX haptic bypass (silently ignored when only AX Agent is attached)
            if res.ok and self.score > prev_score and self._haptic_on_merge:
                host.trigger_haptic_pulse(actor, *self._merge_haptic)
            elif not res.ok and res.code == "no_effect":
                host.trigger_haptic_pulse(actor, *self._blocked_haptic)

            if res.ok:
                self.sync_exposed(host, actor, force_advance_seq=True)
            need_frame = True

        if need_frame:
            self._emit_all(host, actor)
        return need_frame


if __name__ == "__main__":
    from gamejack import GameJackInHost

    class _DemoGamepadBackend:
        def __init__(self) -> None:
            self.haptics: list[tuple[str, float, float, int]] = []

        def on_reset_signal(self, actor: str, action: str) -> None:
            _ = (actor, action)

        def on_haptic_pulse(
            self,
            actor: str,
            low_freq: float,
            high_freq: float,
            duration_ms: int,
        ) -> None:
            self.haptics.append((actor, low_freq, high_freq, duration_ms))

        def on_clear_haptics(self, actor: str) -> None:
            _ = actor

    game = Board2048(seed=2048)
    host = GameJackInHost()
    gamepad = _DemoGamepadBackend()
    game.attach_gj(host)

    # 1. Agent joins + local gamepad binds to the same slot
    host.attach_connection("conn_1", ["player_1"])
    host.bind_local_device("player_1", gamepad)
    game.step_gj(host)
    out1 = host.drain_outbound()
    assert len(out1) == 1 and out1[0].message["type"] == "frame"
    seq1 = out1[0].message["seq"]

    # 2. Agent sends valid `left` with matching strict_seq -> ack + frame (seq advances)
    host.submit_network_message(
        "conn_1",
        {"type": "act", "id": "r_01", "action": "left", "params": {}, "state_seq": seq1},
    )
    game.step_gj(host)
    out2 = host.drain_outbound()
    assert [r.message["type"] for r in out2] == ["ack", "frame"]
    assert out2[0].message["ok"] is True
    seq2 = out2[1].message["seq"]
    assert seq2 > seq1

    # 3. Local physical device triggers merge -> UX receives haptic, AX receives clean frame
    host.submit_local_act("player_1", "up", {})
    game.step_gj(host)
    out3 = host.drain_outbound()
    assert len(out3) == 1 and out3[0].message["type"] == "frame"
    assert out3[0].message["state"]["moves"] == 2
    assert out3[0].message["seq"] > seq2

    print(
        f"OK: seq={seq1}->{seq2}->{out3[0].message['seq']} "
        f"moves={out3[0].message['state']['moves']} "
        f"score={out3[0].message['state']['score']} "
        f"ux_haptics={gamepad.haptics}"
    )
