"""Conformance & unit tests for the `gamejack.GameAdapter` SDK and `gj` CLI."""

from __future__ import annotations

import asyncio
import random
import subprocess
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from conformance.check_server import run_checks
from gamejack import GameAdapter, create_server
from gamejack.adapter import validate_params


class GuessGame(GameAdapter):
    max_players = 1
    rules_summary = "系统随机想了一个 1~10 的整数，你来猜大小直到猜中。"

    def __init__(self) -> None:
        super().__init__()
        self._seed = random.randint(1, 10000)
        self._target = random.Random(self._seed).randint(1, 10)
        self.steps = 0

    def on_start(self) -> str:
        self.active_seat = "player_1"
        return "我想好了 1~10 的数字，开始猜吧！"

    def get_state(self, seat_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        return {}, {"steps": self.steps}, {"status": self.status}

    def get_actions(self, seat_id: str) -> list[dict[str, Any]]:
        return [{
            "action": "guess",
            "label": "猜一个数字",
            "desc": "提交 1~10 的整数",
            "params": {"number": {"type": "int", "min": 1, "max": 10}},
        }]

    def on_action(self, seat_id: str, action: str, params: dict[str, Any]) -> str:
        self.steps += 1
        n = params["number"]
        if n == self._target:
            self.finish(winner=seat_id)
            return f"猜中了！答案是 {self._target}，共猜 {self.steps} 次。"
        return f"{n} 太小了，再猜！" if n < self._target else f"{n} 太大了，再猜！"


def test_validate_params_strictness() -> None:
    schema = {
        "n": {"type": "int", "min": 1, "max": 10},
        "mode": {"type": "enum", "values": ["a", "b"], "optional": True},
        "tags": {"type": "string[]", "min_items": 1, "max_items": 2, "unique_items": True, "optional": True},
    }
    assert validate_params(schema, {"n": 5}) is None
    assert validate_params(schema, {"n": True}) is not None, "bool must not pass int validation"
    assert validate_params(schema, {"n": 0}) is not None, "min bound must be enforced"
    assert validate_params(schema, {"n": 11}) is not None, "max bound must be enforced"
    assert validate_params(schema, {"n": 5, "mode": "c"}) is not None, "enum must be enforced"
    assert validate_params(schema, {"n": 5, "tags": ["x", "x"]}) is not None, "unique_items must be enforced"
    assert validate_params(schema, {"n": 5, "extra": 1}) is not None, "unexpected param must be rejected"
    print("[PASS] validate_params strict checks")


def test_cli_help() -> None:
    proc = subprocess.run([sys.executable, "-m", "gamejack.cli", "--help"], capture_output=True, text=True)
    assert proc.returncode == 0, f"gj --help failed: {proc.stderr}"
    for sub in ("check", "mcp", "play", "serve"):
        assert sub in proc.stdout, f"Missing subcommand {sub} in help output"
    print("[PASS] gj CLI --help")


async def test_guess_game_conformance() -> None:
    srv = create_server(GuessGame, host="127.0.0.1", port=0, error_recovery="legal_list")
    await srv.start()
    try:
        uri = f"ws://127.0.0.1:{srv.bound_port}"
        code = await run_checks(uri=uri, players=1, skip_spectate=False, timeout=5.0)
        assert code == 0, f"check_server.py failed with code {code}"
        print("[PASS] GuessGame(GameAdapter) passed black-box conformance")
    finally:
        await srv.stop()


def main() -> int:
    test_validate_params_strictness()
    test_cli_help()
    asyncio.run(test_guess_game_conformance())
    print("ALL GAME ADAPTER TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
