"""Minimal single-player GameJack v1.0 example (<50 lines)."""

from __future__ import annotations

from typing import Any

from gamejack import GameAdapter, serve


class GuessNumber(GameAdapter):
    game_name = "guess-number"
    max_players = 1
    rules = "Guess an integer from 1 to 10."
    allow_reset = True

    def __init__(self) -> None:
        super().__init__()
        self._target = 7
        self.steps = 0

    def on_start(self) -> str:
        self.active_seat = "player_1"
        return "Game started."

    def on_reset(self, seed: int | str | None = None) -> str:
        self._target = 3 if seed == 42 else 7
        self.steps = 0
        self.winner = None
        self.active_seat = "player_1"
        return "Reset done."

    def get_state(self, seat: str) -> dict[str, Any]:
        return {"steps": self.steps}

    def get_actions(self, seat: str) -> list[dict[str, Any]]:
        return [
            {
                "name": "guess",
                "description": "Guess an integer between 1 and 10.",
                "params": {"n": {"type": "int", "min": 1, "max": 10}},
            }
        ]

    def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
        self.steps += 1
        n = params["n"]
        if n == self._target:
            self.finish(winner=seat)
            return "Correct!"
        return "Too low." if n < self._target else "Too high."


if __name__ == "__main__":
    serve(GuessNumber, port=8765)
