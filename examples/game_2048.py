"""GameJack v1.0 example: zero-dependency 2048 adapter with HTTP data plane and Web UI server."""

from __future__ import annotations

import argparse
import asyncio
import functools
import random
import threading
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from gamejack import GameAdapter, create_server

DIRECTIONS: dict[str, tuple[str, str]] = {
    "up": ("Up", "Slide all tiles upward and merge equal adjacent numbers."),
    "down": ("Down", "Slide all tiles downward and merge equal adjacent numbers."),
    "left": ("Left", "Slide all tiles left and merge equal adjacent numbers."),
    "right": ("Right", "Slide all tiles right and merge equal adjacent numbers."),
}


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
    """Apply a 2048 slide direction to a 4x4 board. Returns (new_board, gained, moved)."""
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


class Game2048(GameAdapter):
    """Pure GameJack v1.0 2048 adapter using stdlib only (no external engine deps)."""

    game_name = "2048"
    max_players = 1
    rules = "Slide tiles up/down/left/right to merge equal numbers and reach 2048."
    allow_reset = True
    http_data = True
    allow_debug = False
    expose_thoughts = "public"

    def __init__(self, goal: int = 2048, size: int = 4) -> None:
        super().__init__()
        self.goal = goal
        self.size = size
        self._seed: int | str = 2048
        self._rng = random.Random(self._seed)
        self.board: list[list[int]] = [[0] * size for _ in range(size)]
        self.score: int = 0
        self.moves: int = 0
        self.won: bool = False
        self._history: list[dict[str, Any]] = []
        self._dir_counts: Counter[str] = Counter()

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

    def _init_match(self, seed: int | str | None = None) -> None:
        self._seed = random.SystemRandom().randint(1, 2**31 - 1) if seed is None else seed
        self._rng = random.Random(self._seed)
        self.board = [[0] * self.size for _ in range(self.size)]
        self.score = 0
        self.moves = 0
        self.won = False
        self.winner = None
        self._history = []
        self._dir_counts = Counter()
        self._spawn_tile()
        self._spawn_tile()
        self.active_seat = "player_1"

    def _public_snapshot(self) -> dict[str, Any]:
        return {
            "board": [row[:] for row in self.board],
            "score": self.score,
            "best_tile": self._best_tile(),
            "goal": self.goal,
            "moves": self.moves,
            "empty": len(self._empty_cells()),
            "won": self.won,
        }

    # ------------------------------------------------------------ GameAdapter hooks

    def on_start(self) -> str:
        self._init_match(seed=None)
        return f"Game started! Goal: {self.goal}."

    def on_reset(self, seed: int | str | None = None) -> str:
        self._init_match(seed=seed)
        return f"Board reset. Goal: {self.goal}."

    def get_state(self, seat: str) -> dict[str, Any]:
        return self._public_snapshot()

    def get_public_state(self) -> dict[str, Any]:
        return self._public_snapshot()

    def get_actions(self, seat: str) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = []
        for name, (label, description) in DIRECTIONS.items():
            if _slide_board(self.board, name)[2]:
                actions.append({"name": name, "label": label, "description": description})
        return actions

    def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
        new_board, gained, moved = _slide_board(self.board, name)
        if not moved:
            return f"No change on {name}."

        self.board = new_board
        self.score += gained
        self.moves += 1
        self._dir_counts[name] += 1
        self._history.append({"move": self.moves, "action": name, "gained": gained, "score": self.score})

        best = self._best_tile()
        if best >= self.goal:
            self.won = True
            self.finish(winner=seat)
            return f"Slid {name} (+{gained}). Reached {best} — you win!"

        spawned = self._spawn_tile()
        spawn_note = f" Spawned {spawned[2]} at ({spawned[0]}, {spawned[1]})." if spawned else ""
        if not self._has_any_move():
            self.finish(winner=None)
            return f"Slid {name} (+{gained}).{spawn_note} No moves left — game over."
        return f"Slid {name} (+{gained}).{spawn_note}"

    # ------------------------------------------------------- HTTP data-plane hooks

    def get_http_query(self, seat: str | None, view: str, topic: str) -> Any:
        if topic == "stats":
            return {
                "score": self.score,
                "best_tile": self._best_tile(),
                "moves": self.moves,
                "empty": len(self._empty_cells()),
                "goal": self.goal,
                "history_len": len(self._history),
                "direction_counts": dict(self._dir_counts),
            }
        return None

    def get_replay(self) -> dict[str, Any]:
        return {
            "type": "replay",
            "v": "1.0",
            "game": self.game_name,
            "seed": self._seed,
            "winner": self.winner,
            "steps": self.moves,
            "history": list(self._history),
        }

    def on_debug_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "board" in patch:
            b = patch["board"]
            if (
                not isinstance(b, list)
                or len(b) != self.size
                or any(
                    not isinstance(row, list)
                    or len(row) != self.size
                    or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in row)
                    for row in b
                )
            ):
                raise ValueError(f"board must be a {self.size}x{self.size} matrix of non-negative ints")
            self.board = [row[:] for row in b]
        if "score" in patch:
            sc = patch["score"]
            if not isinstance(sc, int) or isinstance(sc, bool) or sc < 0:
                raise ValueError("score must be a non-negative int")
            self.score = sc
        if "goal" in patch:
            g = patch["goal"]
            if not isinstance(g, int) or isinstance(g, bool) or g <= 0:
                raise ValueError("goal must be a positive int")
            self.goal = g
        return {"score": self.score, "best_tile": self._best_tile(), "goal": self.goal}


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


def _start_ui_server(host: str, ui_port: int) -> ThreadingHTTPServer:
    examples_dir = Path(__file__).resolve().parent
    handler = functools.partial(_QuietHandler, directory=str(examples_dir))
    httpd = ThreadingHTTPServer((host, ui_port), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


async def _run(args: argparse.Namespace) -> None:
    allow_debug = bool(args.debug_token)
    srv = create_server(
        Game2048,
        host=args.host,
        port=args.port,
        allow_replay=args.allow_replay,
        allow_debug=allow_debug,
        debug_token=args.debug_token,
    )
    await srv.start()

    httpd: ThreadingHTTPServer | None = None
    if not args.no_ui:
        httpd = _start_ui_server(args.host, args.ui_port)

    ws_url = f"ws://{args.host}:{srv.bound_port}"
    print(f"GameJack v1.0 2048 running:")
    print(f"  WS server : {ws_url}")
    if httpd is not None:
        print(f"  Web UI    : http://{args.host}:{args.ui_port}/game_2048.html")
    print(f"  Check     : gj check {ws_url} --players 1")
    print(f"  MCP       : gj mcp --uri {ws_url}")
    try:
        await asyncio.Future()
    finally:
        await srv.stop()
        if httpd is not None:
            httpd.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run GameJack v1.0 2048 example server + optional Web UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="WebSocket/HTTP port (default: 8765)")
    parser.add_argument("--ui-port", type=int, default=8766, help="Static Web UI port (default: 8766)")
    parser.add_argument("--no-ui", action="store_true", help="Disable static Web UI HTTP server")
    parser.add_argument("--debug-token", default=None, help="Enable POST /debug/state with this independent Bearer token")
    parser.add_argument("--no-replay", dest="allow_replay", action="store_false", help="Disable post-match GET /replay")
    parser.set_defaults(allow_replay=True)
    args = parser.parse_args()
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
