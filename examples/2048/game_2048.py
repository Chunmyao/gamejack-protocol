"""GameJack v1.0 example: zero-dependency 2048 adapter with HTTP data plane and Web UI server."""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import random
import sys
import threading
import urllib.error
import urllib.request
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from gamejack import GameAdapter, create_server

_EXAMPLES_DIR = str(Path(__file__).resolve().parent)
if _EXAMPLES_DIR not in sys.path:
    sys.path.insert(0, _EXAMPLES_DIR)
from ai_driver_2048 import BuiltinAI2048Driver  # noqa: E402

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
        self._last_move: str | None = None
        self._last_spawn: list[int] | None = None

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
        self._last_move = None
        self._last_spawn = None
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
            "last_move": self._last_move,
            "last_spawn": list(self._last_spawn) if self._last_spawn is not None else None,
            "direction_counts": dict(self._dir_counts),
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
        self._last_move = name

        best = self._best_tile()
        if best >= self.goal:
            self._last_spawn = None
            self._history.append(
                {
                    "move": self.moves,
                    "action": name,
                    "gained": gained,
                    "score": self.score,
                    "best_tile": best,
                    "board": [row[:] for row in self.board],
                }
            )
            self.won = True
            self.finish(winner=seat)
            return f"Slid {name} (+{gained}). Reached {best} — you win!"

        spawned = self._spawn_tile()
        self._last_spawn = list(spawned) if spawned else None
        self._history.append(
            {
                "move": self.moves,
                "action": name,
                "gained": gained,
                "score": self.score,
                "best_tile": best,
                "board": [row[:] for row in self.board],
                "spawn": list(spawned) if spawned else None,
            }
        )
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
        self._last_move = None
        self._last_spawn = None
        return {"score": self.score, "best_tile": self._best_tile(), "goal": self.goal}


async def _force_reset_room(srv: Any) -> dict[str, Any]:
    """Force-reset the room (clear seats/tokens/thoughts) for local operator recovery."""
    async with srv._lock:
        old_conns = list(srv._connections.values())
        srv._connections.clear()
        srv._token_to_seat.clear()
        srv._seat_to_token.clear()
        srv._ack_cache.clear()
        srv._last_frames.clear()
        srv._last_thoughts.clear()
        srv._last_intents.clear()
        srv._empty_since = None
        srv.game = srv._game_cls()
    for ws in old_conns:
        try:
            await asyncio.wait_for(ws.close(code=4001, reason="room_reset"), timeout=1.0)
        except Exception:
            pass
    return {"ok": True, "phase": srv.game.phase}


async def _disconnect_players(srv: Any) -> int:
    """Disconnect active player connections (built-in or external AI) and open seat immediately.

    Keeps the current board state intact so spectators/replay can still inspect it.
    """
    async with srv._lock:
        old_conns = list(srv._connections.values())
        srv._connections.clear()
        if srv.game.is_full and srv.game.phase != "waiting":
            srv._empty_since = 0.0
    for ws in old_conns:
        try:
            await asyncio.wait_for(ws.close(code=4002, reason="ai_stopped_by_operator"), timeout=1.0)
        except Exception:
            pass
    return len(old_conns)


async def _close_all_ws(srv: Any) -> None:
    """Close all active player & spectator WebSockets so server shutdown returns immediately."""
    async with srv._lock:
        targets = list(srv._connections.values()) + list(srv._spectators.keys())
        srv._connections.clear()
        srv._spectators.clear()
    for ws in targets:
        try:
            await asyncio.wait_for(ws.close(code=1001, reason="server_shutdown"), timeout=0.5)
        except Exception:
            pass


class _QuietHandler(SimpleHTTPRequestHandler):
    api_host: str = "127.0.0.1"
    api_port: int = 8765
    ai_driver: BuiltinAI2048Driver | None = None
    gj_server: Any = None
    gj_loop: asyncio.AbstractEventLoop | None = None
    stop_event: asyncio.Event | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _is_loopback_client(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _send_json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length."})
            return None
        if length < 0 or length > 64 * 1024:
            self._send_json(413, {"error": "Payload too large."})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return None
        if not isinstance(obj, dict):
            self._send_json(400, {"error": "JSON body must be an object."})
            return None
        return obj

    def _proxy(self, method: str, target_path: str, body: bytes | None = None) -> None:
        url = f"http://{self.api_host}:{self.api_port}{target_path}"
        headers: dict[str, str] = {}
        auth = self.headers.get("Authorization")
        if auth:
            headers["Authorization"] = auth
        ctype = self.headers.get("Content-Type")
        if ctype:
            headers["Content-Type"] = ctype
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5.0) as resp:
                data = resp.read()
                status = resp.status
                resp_ctype = resp.headers.get("Content-Type", "application/json; charset=utf-8")
        except urllib.error.HTTPError as exc:
            data = exc.read()
            status = exc.code
            resp_ctype = exc.headers.get("Content-Type", "application/json; charset=utf-8")
        except Exception as exc:
            data = f'{{"error":"upstream unreachable: {type(exc).__name__}"}}'.encode("utf-8")
            status = 502
            resp_ctype = "application/json; charset=utf-8"

        self.send_response(status)
        self.send_header("Content-Type", resp_ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/ai/status":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.ai_driver is None:
                self._send_json(503, {"error": "AI driver unavailable."})
                return
            self._send_json(200, self.ai_driver.status())
            return
        if self.path.startswith("/api/query/") or self.path == "/api/replay" or self.path == "/api/health":
            self._proxy("GET", self.path[len("/api"):])
            return
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        if self.path in ("/api/ai/start", "/api/ai/stop", "/api/ai/takeback"):
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.ai_driver is None:
                self._send_json(503, {"error": "AI driver unavailable."})
                return
            if self.path == "/api/ai/stop":
                self._send_json(200, self.ai_driver.stop())
                return
            if self.path == "/api/ai/takeback":
                self._send_json(200, self.ai_driver.stop(return_token=True))
                return
            cfg = self._read_json_body()
            if cfg is None:
                return
            try:
                status = self.ai_driver.start(cfg)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, status)
            return
        if self.path == "/api/server/shutdown":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.gj_loop is None or self.stop_event is None:
                self._send_json(503, {"error": "Shutdown unavailable."})
                return
            self._send_json(200, {"ok": True, "message": "Shutting down..."})
            self.wfile.flush()
            self.gj_loop.call_soon_threadsafe(self.gj_loop.call_later, 0.05, self.stop_event.set)
            return
        if self.path == "/api/ai/quit":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            ai_status = self.ai_driver.stop() if self.ai_driver is not None else None
            disconnected = 0
            if self.gj_server is not None and self.gj_loop is not None:
                try:
                    disconnected = asyncio.run_coroutine_threadsafe(
                        _disconnect_players(self.gj_server),
                        self.gj_loop,
                    ).result(timeout=5.0)
                except Exception as exc:
                    self._send_json(500, {"error": f"Quit AI failed: {exc}"})
                    return
            self._send_json(200, {"ok": True, "disconnected": disconnected, "ai": ai_status})
            return
        if self.path == "/api/room/reset":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.ai_driver is not None:
                self.ai_driver.stop()
            if self.gj_server is None or self.gj_loop is None:
                self._send_json(503, {"error": "Room server unavailable."})
                return
            try:
                res = asyncio.run_coroutine_threadsafe(_force_reset_room(self.gj_server), self.gj_loop).result(timeout=5.0)
            except Exception as exc:
                self._send_json(500, {"error": f"Reset failed: {exc}"})
                return
            self._send_json(200, res)
            return
        if self.path == "/api/debug/state":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > 64 * 1024:
                self.send_response(413)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = self.rfile.read(length) if length > 0 else b"{}"
            self._proxy("POST", "/debug/state", body=body)
            return
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _start_ui_server(
    host: str,
    ui_port: int,
    api_port: int = 8765,
    srv: Any = None,
    loop: asyncio.AbstractEventLoop | None = None,
    stop_event: asyncio.Event | None = None,
) -> ThreadingHTTPServer:
    examples_dir = Path(__file__).resolve().parent
    driver = BuiltinAI2048Driver(f"ws://{host}:{api_port}")

    class _BoundHandler(_QuietHandler):
        pass

    _BoundHandler.api_host = host
    _BoundHandler.api_port = api_port
    _BoundHandler.ai_driver = driver
    _BoundHandler.gj_server = srv
    _BoundHandler.gj_loop = loop
    _BoundHandler.stop_event = stop_event
    handler = functools.partial(_BoundHandler, directory=str(examples_dir))
    httpd = ThreadingHTTPServer((host, ui_port), handler)
    httpd.daemon_threads = True
    httpd._ai_driver = driver  # type: ignore[attr-defined]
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

    stop_event = asyncio.Event()
    httpd: ThreadingHTTPServer | None = None
    if not args.no_ui:
        httpd = _start_ui_server(
            args.host,
            args.ui_port,
            api_port=srv.bound_port,
            srv=srv,
            loop=asyncio.get_running_loop(),
            stop_event=stop_event,
        )

    ws_url = f"ws://{args.host}:{srv.bound_port}"
    print(f"GameJack v1.0 2048 running:")
    print(f"  WS server : {ws_url}")
    if httpd is not None:
        print(f"  Web UI    : http://{args.host}:{args.ui_port}/game_2048.html")
    print(f"  Check     : gj check {ws_url} --players 1")
    print(f"  MCP       : gj mcp --uri {ws_url}")
    try:
        await stop_event.wait()
    finally:
        if httpd is not None:
            drv = getattr(httpd, "_ai_driver", None)
            if drv is not None:
                drv.stop()
        await _close_all_ws(srv)
        try:
            await asyncio.wait_for(srv.stop(), timeout=1.5)
        except (asyncio.TimeoutError, TimeoutError):
            pass
        if httpd is not None:
            t_sd = threading.Thread(target=httpd.shutdown, daemon=True)
            t_sd.start()
            t_sd.join(timeout=1.0)
            try:
                httpd.server_close()
            except Exception:
                pass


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
