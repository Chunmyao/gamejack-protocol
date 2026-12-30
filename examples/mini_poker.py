"""Minimal 2-player hidden-card + HTTP data-plane GameJack v1.0 example (<90 lines)."""

from __future__ import annotations

from typing import Any

from gamejack import GameAdapter, serve


class MiniPoker(GameAdapter):
    game_name = "mini-poker"
    max_players = 2
    rules = "2-player hidden-card demo. Check to pass turn or fold to concede."
    http_data = True

    def __init__(self) -> None:
        super().__init__()
        self._hands = {"player_1": ["AS", "KH"], "player_2": ["2C", "7D"]}
        self.pot = 10

    def on_start(self) -> str:
        self.active_seat = "player_1"
        return "Dealt hole cards."

    def get_state(self, seat: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        return (
            {"hand": list(self._hands[seat])},
            {"card_count": len(self._hands[seat])},
            {"pot": self.pot, "active_seat": self.active_seat},
        )

    def get_public_state(self) -> dict[str, Any]:
        return {"pot": self.pot, "active_seat": self.active_seat}

    def get_actions(self, seat: str) -> list[dict[str, Any]]:
        return [{"name": "check"}, {"name": "fold", "destructive": True}]

    def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
        if name == "fold":
            self.finish(winner="player_2" if seat == "player_1" else "player_1")
            return f"{seat} folded."
        self.active_seat = "player_2" if seat == "player_1" else "player_1"
        return f"{seat} checked."

    def get_http_query(self, seat: str | None, view: str, topic: str) -> Any:
        if topic == "table":
            return {"pot": self.pot, "seat": seat, "view": view}
        if topic == "hand":
            if seat in self._hands:
                return {"hand": list(self._hands[seat])}
            raise PermissionError("Forbidden")
        return None


if __name__ == "__main__":
    serve(MiniPoker, port=8765)
