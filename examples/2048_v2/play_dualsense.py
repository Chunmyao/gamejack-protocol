"""Play GameJack v2 2048 locally with a DualSense controller (zero AI / zero network).

Controls (SDL2 standard mapping):
- D-Pad: Move tiles (or navigate menu when open)
- Cross (×): Open menu during play (confirm inside menu); direct restart after Game Over / Win
- Circle (○) / Options: Close menu (Options also opens menu during play)
- Blocked direction (rejected by Host gate): Controller rumble (toggleable in menu)
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import pygame  # noqa: E402

from board_2048 import Board2048, GameSettings  # noqa: E402
from dualsense_backend import DualSenseBackend  # noqa: E402
from gamejack.v2 import GameJackInHost  # noqa: E402

WINDOW_W = 480
WINDOW_H = 580
BOARD_SIZE = 4
BOARD_RECT = pygame.Rect(32, 128, 416, 416)
TILE_GAP = 10
TILE_RADIUS = 10

BG_COLOR = (22, 24, 30)
BOARD_BG = (42, 46, 56)
CARD_BG = (35, 39, 48)
MENU_BG = (30, 34, 44)
MENU_BORDER = (74, 82, 102)
MENU_SELECTED_BG = (68, 114, 196)
MENU_ITEM_BG = (44, 49, 62)
TEXT_LIGHT = (242, 244, 248)
TEXT_MUTED = (165, 173, 189)
STATUS_OK = (72, 199, 142)
STATUS_WAIT = (240, 190, 82)
STATUS_OFF = (150, 158, 174)
RUMBLE_FLASH = (235, 87, 87)

TILE_COLORS: dict[int, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    0: ((54, 59, 72), TEXT_MUTED),
    2: ((238, 228, 218), (62, 58, 54)),
    4: ((237, 224, 200), (62, 58, 54)),
    8: ((242, 177, 121), (255, 250, 245)),
    16: ((245, 149, 99), (255, 250, 245)),
    32: ((246, 124, 95), (255, 250, 245)),
    64: ((246, 94, 59), (255, 250, 245)),
    128: ((237, 207, 114), (255, 250, 245)),
    256: ((237, 204, 97), (255, 250, 245)),
    512: ((237, 200, 80), (255, 250, 245)),
    1024: ((237, 197, 63), (255, 250, 245)),
    2048: ((237, 194, 46), (255, 250, 245)),
}


class PauseMenu:
    """UX-layer pause/settings menu synced with Host `paused` gate."""

    def __init__(self) -> None:
        self.is_open: bool = False
        self.selected: int = 0
        self.quit_requested: bool = False
        self._item_count: int = 4

    def open(self) -> None:
        self.is_open = True
        # Default to "继续游戏" so double-tapping × cannot accidentally restart.
        self.selected = 0

    def close(self) -> None:
        self.is_open = False

    def navigate(self, direction: str, dualsense: DualSenseBackend) -> None:
        if direction == "up":
            self.selected = (self.selected - 1) % self._item_count
        elif direction == "down":
            self.selected = (self.selected + 1) % self._item_count
        elif direction in ("left", "right") and self.selected == 2:
            dualsense.toggle_rumble()

    def labels(self, dualsense: DualSenseBackend) -> list[str]:
        rumble_text = "开" if dualsense.rumble_enabled else "关"
        return [
            "继续游戏",
            "重新开始",
            f"震动：{rumble_text}",
            "退出游戏",
        ]

    def confirm(
        self,
        dualsense: DualSenseBackend,
        *,
        on_close: Any = None,
        on_restart: Any = None,
    ) -> None:
        if self.selected == 0:
            if callable(on_close):
                on_close()
            else:
                self.close()
        elif self.selected == 1:
            if callable(on_restart):
                on_restart()
            else:
                dualsense.trigger_restart()
                self.close()
        elif self.selected == 2:
            dualsense.toggle_rumble()
        elif self.selected == 3:
            self.quit_requested = True
            self.close()


def _load_font(size: int, bold: bool = False) -> pygame.font.Font:
    for name in ("Microsoft YaHei", "SimHei", "Segoe UI", "Arial", "DejaVu Sans"):
        path = pygame.font.match_font(name, bold=bold)
        if path:
            return pygame.font.Font(path, size)
    return pygame.font.Font(None, size)


def _draw_menu(
    surface: pygame.Surface,
    menu: PauseMenu,
    dualsense: DualSenseBackend,
    fonts: dict[str, pygame.font.Font],
) -> None:
    overlay = pygame.Surface(BOARD_RECT.size, pygame.SRCALPHA)
    overlay.fill((14, 16, 22, 195))
    surface.blit(overlay, BOARD_RECT.topleft)

    card_rect = pygame.Rect(0, 0, 296, 344)
    card_rect.center = BOARD_RECT.center
    pygame.draw.rect(surface, MENU_BG, card_rect, border_radius=14)
    pygame.draw.rect(surface, MENU_BORDER, card_rect, width=2, border_radius=14)

    title_surf = fonts["menu_title"].render("菜单", True, TEXT_LIGHT)
    surface.blit(title_surf, title_surf.get_rect(center=(card_rect.centerx, card_rect.top + 38)))

    labels = menu.labels(dualsense)
    item_w = card_rect.width - 48
    item_h = 46
    start_y = card_rect.top + 74
    gap = 12

    for idx, label in enumerate(labels):
        irect = pygame.Rect(card_rect.left + 24, start_y + idx * (item_h + gap), item_w, item_h)
        is_sel = idx == menu.selected
        bg = MENU_SELECTED_BG if is_sel else MENU_ITEM_BG
        pygame.draw.rect(surface, bg, irect, border_radius=9)
        if is_sel:
            pygame.draw.rect(surface, (130, 170, 240), irect, width=2, border_radius=9)
        text = f"▸  {label}" if is_sel else label
        txt_surf = fonts["menu_item"].render(text, True, TEXT_LIGHT if is_sel else TEXT_MUTED)
        surface.blit(txt_surf, txt_surf.get_rect(center=irect.center))

    hint_surf = fonts["small"].render("十字键选择  |  × 确认", True, TEXT_MUTED)
    surface.blit(hint_surf, hint_surf.get_rect(center=(card_rect.centerx, card_rect.bottom - 22)))


def _draw_board(
    surface: pygame.Surface,
    state: dict[str, Any],
    phase: str,
    dualsense: DualSenseBackend,
    menu: PauseMenu,
    fonts: dict[str, pygame.font.Font],
    now_ticks: int,
) -> None:
    surface.fill(BG_COLOR)

    # Title
    title_surf = fonts["title"].render("2048", True, TEXT_LIGHT)
    surface.blit(title_surf, (32, 22))

    # Score & Best cards
    score_rect = pygame.Rect(244, 24, 96, 52)
    best_rect = pygame.Rect(352, 24, 96, 52)
    for rect, label, val in (
        (score_rect, "SCORE", state["score"]),
        (best_rect, "BEST", state["best_tile"]),
    ):
        pygame.draw.rect(surface, CARD_BG, rect, border_radius=8)
        lbl_surf = fonts["label"].render(label, True, TEXT_MUTED)
        val_surf = fonts["score"].render(str(val), True, TEXT_LIGHT)
        surface.blit(lbl_surf, lbl_surf.get_rect(center=(rect.centerx, rect.top + 15)))
        surface.blit(val_surf, val_surf.get_rect(center=(rect.centerx, rect.top + 36)))

    # Controller connection status + rumble badge
    name = dualsense.connected_name
    if name:
        pill_color = STATUS_OK
        pill_text = f"● {name[:24]}"
    else:
        pill_color = STATUS_WAIT
        pill_text = "● 等待 DualSense 连接..."
    pill_surf = fonts["small"].render(pill_text, True, pill_color)
    surface.blit(pill_surf, (32, 92))

    rumble_badge = "震动: 开" if dualsense.rumble_enabled else "震动: 关"
    rumble_color = STATUS_OK if dualsense.rumble_enabled else STATUS_OFF
    rb_surf = fonts["small"].render(rumble_badge, True, rumble_color)
    surface.blit(rb_surf, rb_surf.get_rect(topright=(BOARD_RECT.right, 92)))

    # Board container (brief red border flash on blocked-move rumble)
    pygame.draw.rect(surface, BOARD_BG, BOARD_RECT, border_radius=12)
    if (
        dualsense.rumble_enabled
        and dualsense.last_rumble_ticks >= 0
        and (now_ticks - dualsense.last_rumble_ticks) < 150
    ):
        pygame.draw.rect(surface, RUMBLE_FLASH, BOARD_RECT, width=4, border_radius=12)

    # 4x4 Tiles
    tile_w = (BOARD_RECT.width - TILE_GAP * (BOARD_SIZE + 1)) // BOARD_SIZE
    board = state["board"]
    for r in range(BOARD_SIZE):
        for c in range(BOARD_SIZE):
            val = board[r][c]
            bg, fg = TILE_COLORS.get(val, ((60, 58, 50), (255, 250, 245)))
            tx = BOARD_RECT.left + TILE_GAP + c * (tile_w + TILE_GAP)
            ty = BOARD_RECT.top + TILE_GAP + r * (tile_w + TILE_GAP)
            trect = pygame.Rect(tx, ty, tile_w, tile_w)
            pygame.draw.rect(surface, bg, trect, border_radius=TILE_RADIUS)
            if val:
                font_key = "tile_lg" if val < 100 else ("tile_md" if val < 1000 else "tile_sm")
                num_surf = fonts[font_key].render(str(val), True, fg)
                surface.blit(num_surf, num_surf.get_rect(center=trect.center))

    is_finished = phase in ("game_over", "won")

    # Menu modal takes precedence over end-of-game overlay when open
    if menu.is_open:
        _draw_menu(surface, menu, dualsense, fonts)
    elif is_finished:
        overlay = pygame.Surface(BOARD_RECT.size, pygame.SRCALPHA)
        overlay.fill((18, 20, 26, 185))
        surface.blit(overlay, BOARD_RECT.topleft)
        heading = "达成 2048!" if phase == "won" else "游戏结束"
        h_surf = fonts["overlay"].render(heading, True, (245, 210, 90) if phase == "won" else TEXT_LIGHT)
        sub_surf = fonts["small"].render("按 × 直接重新开始", True, TEXT_MUTED)
        surface.blit(h_surf, h_surf.get_rect(center=(BOARD_RECT.centerx, BOARD_RECT.centery - 18)))
        surface.blit(sub_surf, sub_surf.get_rect(center=(BOARD_RECT.centerx, BOARD_RECT.centery + 24)))

    # Footer controls hint
    if is_finished:
        footer_text = "十字键移动  |  × 直接重开"
    else:
        footer_text = "十字键移动  |  × 菜单（重开 / 震动开关）"
    footer_surf = fonts["small"].render(footer_text, True, TEXT_MUTED)
    surface.blit(footer_surf, footer_surf.get_rect(center=(WINDOW_W // 2, WINDOW_H - 18)))


def _build_fonts() -> dict[str, pygame.font.Font]:
    return {
        "title": _load_font(40, bold=True),
        "label": _load_font(12, bold=True),
        "score": _load_font(20, bold=True),
        "small": _load_font(14),
        "menu_title": _load_font(24, bold=True),
        "menu_item": _load_font(18, bold=True),
        "tile_lg": _load_font(34, bold=True),
        "tile_md": _load_font(28, bold=True),
        "tile_sm": _load_font(22, bold=True),
        "overlay": _load_font(36, bold=True),
    }


def _dispatch_controller_event(
    event: Any,
    game: Board2048,
    host: GameJackInHost,
    dualsense: DualSenseBackend,
    menu: PauseMenu,
    is_finished: bool,
) -> None:
    def _open_menu() -> None:
        menu.open()
        game.set_paused(host, True)

    def _close_menu() -> None:
        menu.close()
        game.set_paused(host, False)

    def _authorized_restart() -> None:
        menu.close()
        game.set_paused(host, False)
        dualsense.trigger_restart()

    dualsense.handle_event(
        event,
        menu_open=menu.is_open,
        direct_restart=is_finished,
        on_open_menu=_open_menu,
        on_menu_nav=lambda d: menu.navigate(d, dualsense),
        on_menu_confirm=lambda: menu.confirm(
            dualsense,
            on_close=_close_menu,
            on_restart=_authorized_restart,
        ),
        on_menu_close=_close_menu,
    )


def _run_self_test() -> int:
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    pygame.init()
    surface = pygame.Surface((WINDOW_W, WINDOW_H))
    fonts = _build_fonts()

    class _MockController:
        id = 1
        name = "Mock DualSense Wireless Controller"

        def __init__(self) -> None:
            self.rumbles: list[tuple[float, float, int]] = []

        def rumble(self, low: float, high: float, duration_ms: int) -> bool:
            self.rumbles.append((low, high, duration_ms))
            return True

        def quit(self) -> None:
            pass

    class _Event:
        def __init__(self, etype: int, button: int, instance_id: int = 1) -> None:
            self.type = etype
            self.button = button
            self.instance_id = instance_id

    settings = GameSettings()
    game = Board2048(
        seed=2048,
        settings=settings,
        haptic_on_merge=False,
        blocked_haptic=(0.6, 0.8, 120),
    )
    host = GameJackInHost()
    dualsense = DualSenseBackend(
        host,
        actor="player_1",
        settings=settings,
        blocked_haptic=(0.6, 0.8, 120),
    )
    menu = PauseMenu()
    game.attach_gj(host, allowed_backends="local")

    mock_ctrl = _MockController()
    dualsense._controller = mock_ctrl
    host.bind_local_device("player_1", dualsense)
    game.step_gj(host)

    # Setup a mergeable board where `up` is dead and `left` is valid
    game.board = [
        [2, 2, 0, 0],
        [0, 0, 0, 0],
        [0, 0, 0, 0],
        [0, 0, 0, 0],
    ]
    game.sync_exposed(host)
    exp = host.get_exposed("player_1")
    assert exp.name == "playing"
    assert "up" not in exp.actions and "left" in exp.actions and "restart" in exp.actions

    # 1. Valid merge advances current_seq and MUST NOT rumble
    seq_before = host.get_current_seq("player_1")
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_LEFT),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert game.score == 4 and game.moves == 1
    assert host.get_current_seq("player_1") > seq_before
    assert mock_ctrl.rumbles == [], f"Expected NO rumble on merge, got {mock_ctrl.rumbles}"

    # 2. Pressing × during active play opens menu & sets Host gate to paused/[]
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert menu.is_open and menu.selected == 0
    assert host.get_exposed("player_1").name == "paused"
    assert host.get_exposed("player_1").actions == ()
    assert game.score == 4 and game.moves == 1

    # Render menu-open frame
    _draw_board(surface, game.gj_state(), game.phase, dualsense, menu, fonts, pygame.time.get_ticks())

    # 3. D-pad while menu is open navigates menu only, does NOT move the board
    moves_before = game.moves
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_DOWN),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_DOWN),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert menu.selected == 2 and game.moves == moves_before

    # 4. Toggle rumble OFF -> close menu restores playing -> dead direction produces ZERO rumbles
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert not dualsense.rumble_enabled and not settings.rumble_enabled and menu.is_open
    mock_ctrl.rumbles.clear()

    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_B),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert not menu.is_open and host.get_exposed("player_1").name == "playing"

    # Set board where `up` is definitely dead
    game.board = [
        [4, 8, 16, 32],
        [0, 0, 0, 0],
        [0, 0, 0, 0],
        [0, 0, 0, 0],
    ]
    game.sync_exposed(host)
    assert "up" not in host.get_exposed("player_1").actions

    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert mock_ctrl.rumbles == [], f"Expected NO rumble when disabled, got {mock_ctrl.rumbles}"

    # 5. Re-open menu, toggle rumble back ON, close menu -> dead direction blocked by Host gate -> rumbles (0.6, 0.8, 120)
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert menu.selected == 3  # 0 -> 3 (退出游戏)
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert menu.selected == 2  # 3 -> 2 (震动)
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert dualsense.rumble_enabled and settings.rumble_enabled
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_B),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert mock_ctrl.rumbles == [(0.6, 0.8, 120)], f"Expected blocked rumble, got {mock_ctrl.rumbles}"

    # 6. Open menu -> navigate to 重新开始 (index 1) -> authorized restart resets board & closes menu
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_DOWN),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert menu.selected == 1
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert not menu.is_open and game.score == 0 and game.moves == 0 and host.get_exposed("player_1").name == "playing"

    # 7. Game Over exposes only ["restart"] and pressing × directly restarts without opening menu
    game.game_over = True
    game.sync_exposed(host)
    assert host.get_exposed("player_1").name == "game_over"
    assert host.get_exposed("player_1").actions == ("restart",)
    _draw_board(surface, game.gj_state(), game.phase, dualsense, menu, fonts, pygame.time.get_ticks())
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert not menu.is_open and not game.game_over and game.score == 0 and game.moves == 0

    # 8. Open menu -> wrap UP to 退出游戏 (index 3) -> confirm sets quit_requested and closes menu
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert menu.selected == 3
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game,
        host,
        dualsense,
        menu,
        game.phase in ("game_over", "won"),
    )
    assert menu.quit_requested is True and not menu.is_open

    # Render normal frame
    _draw_board(surface, game.gj_state(), game.phase, dualsense, menu, fonts, pygame.time.get_ticks())
    dualsense.close()
    pygame.quit()
    print(
        "SELF-TEST PASSED: ax_gate=ok, paused_gate=ok, seq_advance=ok, "
        "rumble_toggle=ok, blocked_gate_rumble=(0.6, 0.8, 120), merge=silent, "
        "menu_restart=ok, gameover_direct_restart=ok, menu_quit=ok, render=ok"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Play GameJack v2 2048 with DualSense")
    parser.add_argument("--self-test", action="store_true", help="Run headless verification and exit")
    args = parser.parse_args()

    if args.self_test:
        return _run_self_test()

    pygame.init()
    screen = pygame.display.set_mode((WINDOW_W, WINDOW_H))
    pygame.display.set_caption("GameJack v2 — 2048 (DualSense)")
    clock = pygame.time.Clock()
    fonts = _build_fonts()

    settings = GameSettings()
    game = Board2048(
        seed=None,
        settings=settings,
        haptic_on_merge=False,
        blocked_haptic=(0.6, 0.8, 120),
    )
    host = GameJackInHost()
    dualsense = DualSenseBackend(
        host,
        actor="player_1",
        settings=settings,
        blocked_haptic=(0.6, 0.8, 120),
    )
    menu = PauseMenu()
    game.attach_gj(host, allowed_backends="local")
    dualsense.init_controller()

    running = True
    try:
        while running:
            dt_ms = clock.tick(60)
            is_finished = game.phase in ("game_over", "won")
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                    if menu.is_open:
                        menu.close()
                        game.set_paused(host, False)
                    else:
                        running = False
                else:
                    _dispatch_controller_event(event, game, host, dualsense, menu, is_finished)

            if menu.quit_requested:
                running = False
                break

            game.step_gj(host, dt_ms=max(1, dt_ms))
            if (game.game_over or game.won) and menu.is_open:
                menu.close()
                game.set_paused(host, False)
            _draw_board(screen, game.gj_state(), game.phase, dualsense, menu, fonts, pygame.time.get_ticks())
            pygame.display.flip()
    finally:
        dualsense.close()
        pygame.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
