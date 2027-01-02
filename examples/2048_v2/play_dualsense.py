"""GameJack v2 2048 runner supporting 4 modes: `gui`, `headless`, `watch`, `assist`.

Modes:
- `gui` (default): Local DualSense + pygame window (zero network, allow_settings=False)
- `headless`: Pure asyncio WebSocket server (zero pygame / display, allow_settings=False)
- `watch`: pygame window + WebSocket server (no DualSense, human watches AI play)
- `assist`: pygame window + DualSense + WebSocket server (allow_settings=True, menu focus synced)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from board_2048 import Board2048, GameSettings  # noqa: E402
from gamejack.v2 import AgentBackend, GameJackInHost, ThreadedAgentBackend  # noqa: E402

WINDOW_W = 480
WINDOW_H = 580
BOARD_SIZE = 4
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
STATUS_WATCH = (112, 172, 255)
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
        self.selected = 0

    def close(self) -> None:
        self.is_open = False

    def navigate(self, direction: str, dualsense: Any) -> None:
        if direction == "up":
            self.selected = (self.selected - 1) % self._item_count
        elif direction == "down":
            self.selected = (self.selected + 1) % self._item_count
        elif direction in ("left", "right") and self.selected == 2:
            dualsense.toggle_rumble()

    def labels(self, dualsense: Any) -> list[str]:
        rumble_text = "开" if dualsense.rumble_enabled else "关"
        return [
            "继续游戏",
            "重新开始",
            f"震动：{rumble_text}",
            "退出游戏",
        ]

    def focus_payload(self, dualsense: Any) -> dict[str, Any]:
        labels = self.labels(dualsense)
        return {
            "items": labels,
            "selected": self.selected,
            "current": labels[self.selected],
        }

    def confirm(
        self,
        dualsense: Any,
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


def _dispatch_controller_event(
    event: Any,
    game: Board2048,
    host: GameJackInHost,
    dualsense: Any,
    menu: PauseMenu,
    is_finished: bool,
) -> None:
    def _open_menu() -> None:
        menu.open()
        focus = menu.focus_payload(dualsense) if game.allow_settings else None
        game.set_paused(host, True, menu_focus=focus)

    def _close_menu() -> None:
        menu.close()
        game.set_paused(host, False)

    def _nav_menu(direction: str) -> None:
        menu.navigate(direction, dualsense)
        if game.allow_settings and menu.is_open:
            game.update_menu_focus(host, menu.focus_payload(dualsense))

    def _confirm_menu() -> None:
        menu.confirm(
            dualsense,
            on_close=_close_menu,
            on_restart=_authorized_restart,
        )
        if game.allow_settings and menu.is_open:
            game.update_menu_focus(host, menu.focus_payload(dualsense))

    def _authorized_restart() -> None:
        menu.close()
        game.set_paused(host, False)
        dualsense.trigger_restart()

    dualsense.handle_event(
        event,
        menu_open=menu.is_open,
        direct_restart=is_finished,
        on_open_menu=_open_menu,
        on_menu_nav=_nav_menu,
        on_menu_confirm=_confirm_menu,
        on_menu_close=_close_menu,
    )


def _load_font(pygame: Any, size: int, bold: bool = False) -> Any:
    for name in ("Microsoft YaHei", "SimHei", "Segoe UI", "Arial", "DejaVu Sans"):
        path = pygame.font.match_font(name, bold=bold)
        if path:
            return pygame.font.Font(path, size)
    return pygame.font.Font(None, size)


def _build_fonts(pygame: Any) -> dict[str, Any]:
    return {
        "title": _load_font(pygame, 40, bold=True),
        "label": _load_font(pygame, 12, bold=True),
        "score": _load_font(pygame, 20, bold=True),
        "small": _load_font(pygame, 14),
        "menu_title": _load_font(pygame, 24, bold=True),
        "menu_item": _load_font(pygame, 18, bold=True),
        "tile_lg": _load_font(pygame, 34, bold=True),
        "tile_md": _load_font(pygame, 28, bold=True),
        "tile_sm": _load_font(pygame, 22, bold=True),
        "overlay": _load_font(pygame, 36, bold=True),
    }


def _draw_menu(
    pygame: Any,
    surface: Any,
    board_rect: Any,
    menu: PauseMenu,
    dualsense: Any,
    fonts: dict[str, Any],
) -> None:
    overlay = pygame.Surface(board_rect.size, pygame.SRCALPHA)
    overlay.fill((14, 16, 22, 195))
    surface.blit(overlay, board_rect.topleft)

    card_rect = pygame.Rect(0, 0, 296, 344)
    card_rect.center = board_rect.center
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
    pygame: Any,
    surface: Any,
    board_rect: Any,
    state: dict[str, Any],
    phase: str,
    mode: str,
    dualsense: Any | None,
    ws_uri: str | None,
    menu: PauseMenu,
    fonts: dict[str, Any],
    now_ticks: int,
) -> None:
    surface.fill(BG_COLOR)

    title_surf = fonts["title"].render("2048", True, TEXT_LIGHT)
    surface.blit(title_surf, (32, 22))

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

    # Status row
    if mode == "watch":
        pill_color = STATUS_WATCH
        pill_text = f"● WATCH | {ws_uri or ''}"
    else:
        name = dualsense.connected_name if dualsense is not None else None
        if name:
            pill_color = STATUS_OK
            pill_text = f"● {name[:20]}"
        else:
            pill_color = STATUS_WAIT
            pill_text = "● 等待 DualSense 连接..."
        if mode == "assist" and ws_uri:
            port_part = ws_uri.rsplit(":", 1)[-1]
            pill_text = f"{pill_text} | ASSIST :{port_part}"
    pill_surf = fonts["small"].render(pill_text, True, pill_color)
    surface.blit(pill_surf, (32, 92))

    if dualsense is not None:
        rumble_badge = "震动: 开" if dualsense.rumble_enabled else "震动: 关"
        rumble_color = STATUS_OK if dualsense.rumble_enabled else STATUS_OFF
        rb_surf = fonts["small"].render(rumble_badge, True, rumble_color)
        surface.blit(rb_surf, rb_surf.get_rect(topright=(board_rect.right, 92)))

    # Board container (brief red border flash on blocked-move rumble)
    pygame.draw.rect(surface, BOARD_BG, board_rect, border_radius=12)
    if (
        dualsense is not None
        and dualsense.rumble_enabled
        and dualsense.last_rumble_ticks >= 0
        and (now_ticks - dualsense.last_rumble_ticks) < 150
    ):
        pygame.draw.rect(surface, RUMBLE_FLASH, board_rect, width=4, border_radius=12)

    tile_w = (board_rect.width - TILE_GAP * (BOARD_SIZE + 1)) // BOARD_SIZE
    board = state["board"]
    for r in range(BOARD_SIZE):
        for c in range(BOARD_SIZE):
            val = board[r][c]
            bg, fg = TILE_COLORS.get(val, ((60, 58, 50), (255, 250, 245)))
            tx = board_rect.left + TILE_GAP + c * (tile_w + TILE_GAP)
            ty = board_rect.top + TILE_GAP + r * (tile_w + TILE_GAP)
            trect = pygame.Rect(tx, ty, tile_w, tile_w)
            pygame.draw.rect(surface, bg, trect, border_radius=TILE_RADIUS)
            if val:
                font_key = "tile_lg" if val < 100 else ("tile_md" if val < 1000 else "tile_sm")
                num_surf = fonts[font_key].render(str(val), True, fg)
                surface.blit(num_surf, num_surf.get_rect(center=trect.center))

    is_finished = phase in ("game_over", "won")

    if menu.is_open and dualsense is not None:
        _draw_menu(pygame, surface, board_rect, menu, dualsense, fonts)
    elif is_finished:
        overlay = pygame.Surface(board_rect.size, pygame.SRCALPHA)
        overlay.fill((18, 20, 26, 185))
        surface.blit(overlay, board_rect.topleft)
        heading = "达成 2048!" if phase == "won" else "游戏结束"
        h_surf = fonts["overlay"].render(heading, True, (245, 210, 90) if phase == "won" else TEXT_LIGHT)
        sub_text = "等待 AI 重开" if mode == "watch" else "按 × 直接重新开始"
        sub_surf = fonts["small"].render(sub_text, True, TEXT_MUTED)
        surface.blit(h_surf, h_surf.get_rect(center=(board_rect.centerx, board_rect.centery - 18)))
        surface.blit(sub_surf, sub_surf.get_rect(center=(board_rect.centerx, board_rect.centery + 24)))

    if mode == "watch":
        footer_text = "WATCH 模式：仅观战 AI 操作  |  Esc 退出"
    elif is_finished:
        footer_text = "十字键移动  |  × 直接重开"
    elif mode == "assist":
        footer_text = "ASSIST 模式：十字键移动  |  × 菜单（同步读屏/AI）"
    else:
        footer_text = "十字键移动  |  × 菜单（重开 / 震动开关）"
    footer_surf = fonts["small"].render(footer_text, True, TEXT_MUTED)
    surface.blit(footer_surf, footer_surf.get_rect(center=(WINDOW_W // 2, WINDOW_H - 18)))


async def _run_headless(
    host_addr: str,
    port: int,
    origins: list[str],
    seed: int | None,
) -> int:
    """Run pure asyncio headless 2048 v2 server with zero pygame/display dependency."""
    settings = GameSettings()
    game = Board2048(seed=seed, settings=settings, allow_settings=False)
    host = GameJackInHost()
    game.attach_gj(host, actor="player_1", allowed_backends="agent")
    wakeup = asyncio.Event()
    loop = asyncio.get_running_loop()
    backend = AgentBackend(
        host,
        game_name="2048",
        game_version="0.2.0",
        bind_host=host_addr,
        port=port,
        allowed_origins=origins,
        on_message_enqueued=lambda: loop.call_soon_threadsafe(wakeup.set),
    )
    bound_port = await backend.start()
    print(f"Listening on ws://{host_addr}:{bound_port} (mode=headless)", flush=True)
    try:
        while True:
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=0.1)
            except asyncio.TimeoutError:
                pass
            wakeup.clear()
            game.step_gj(host, dt_ms=16)
            await backend.flush_outbound()
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    finally:
        await backend.stop()


def _run_windowed(
    mode: str,
    host_addr: str,
    port: int,
    origins: list[str],
    seed: int | None,
) -> int:
    import pygame
    from dualsense_backend import DualSenseBackend

    use_dualsense = mode in ("gui", "assist")
    use_ws = mode in ("watch", "assist")
    allow_settings = mode == "assist"
    allowed_backends = "any" if mode == "assist" else ("agent" if mode == "watch" else "local")

    pygame.init()
    screen = pygame.display.set_mode((WINDOW_W, WINDOW_H))
    pygame.display.set_caption(f"GameJack v2 — 2048 ({mode})")
    clock = pygame.time.Clock()
    fonts = _build_fonts(pygame)
    board_rect = pygame.Rect(32, 128, 416, 416)

    settings = GameSettings()
    game = Board2048(
        seed=seed,
        settings=settings,
        allow_settings=allow_settings,
        haptic_on_merge=False,
        blocked_haptic=(0.6, 0.8, 120),
    )
    host = GameJackInHost()
    game.attach_gj(host, actor="player_1", allowed_backends=allowed_backends)  # type: ignore[arg-type]

    dualsense: DualSenseBackend | None = None
    if use_dualsense:
        dualsense = DualSenseBackend(
            host,
            actor="player_1",
            settings=settings,
            blocked_haptic=(0.6, 0.8, 120),
        )
        dualsense.init_controller()

    ws_bridge: ThreadedAgentBackend | None = None
    ws_uri: str | None = None
    if use_ws:
        agent_backend = AgentBackend(
            host,
            game_name="2048",
            game_version="0.2.0",
            bind_host=host_addr,
            port=port,
            allowed_origins=origins,
        )
        ws_bridge = ThreadedAgentBackend(agent_backend)
        bound_port = ws_bridge.start()
        ws_uri = f"ws://{host_addr}:{bound_port}"
        print(f"Listening on {ws_uri} (mode={mode})", flush=True)

    menu = PauseMenu()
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
                elif dualsense is not None:
                    _dispatch_controller_event(event, game, host, dualsense, menu, is_finished)

            if menu.quit_requested:
                running = False
                break

            game.step_gj(host, dt_ms=max(1, dt_ms))
            if (game.game_over or game.won) and menu.is_open:
                menu.close()
                game.set_paused(host, False)
            if ws_bridge is not None:
                ws_bridge.flush_outbound()
            else:
                host.drain_outbound()

            _draw_board(
                pygame,
                screen,
                board_rect,
                game.gj_state(),
                game.phase,
                mode,
                dualsense,
                ws_uri,
                menu,
                fonts,
                pygame.time.get_ticks(),
            )
            pygame.display.flip()
    finally:
        if ws_bridge is not None:
            ws_bridge.stop()
        if dualsense is not None:
            dualsense.close()
        pygame.quit()
    return 0


def _run_self_test() -> int:
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    import pygame
    from dualsense_backend import DualSenseBackend

    pygame.init()
    surface = pygame.Surface((WINDOW_W, WINDOW_H))
    board_rect = pygame.Rect(32, 128, 416, 416)
    fonts = _build_fonts(pygame)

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
        allow_settings=False,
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
    assert "settings" not in game.gj_state() and "menu" not in game.gj_state()

    # 1. Valid merge advances current_seq and MUST NOT rumble
    seq_before = host.get_current_seq("player_1")
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_LEFT),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert game.score == 4 and game.moves == 1
    assert host.get_current_seq("player_1") > seq_before
    assert mock_ctrl.rumbles == []

    # 2. Pressing × during active play opens menu & sets Host gate to paused/[]
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert menu.is_open and menu.selected == 0
    assert host.get_exposed("player_1").name == "paused"
    assert host.get_exposed("player_1").actions == ()
    assert "menu" not in game.gj_state()  # gui mode never emits menu focus
    _draw_board(pygame, surface, board_rect, game.gj_state(), game.phase, "gui", dualsense, None, menu, fonts, pygame.time.get_ticks())

    # 3. D-pad while menu is open navigates menu only, does NOT move the board
    moves_before = game.moves
    for _ in range(2):
        _dispatch_controller_event(
            _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_DOWN),
            game, host, dualsense, menu, game.phase in ("game_over", "won"),
        )
    game.step_gj(host)
    assert menu.selected == 2 and game.moves == moves_before

    # 4. Toggle rumble OFF -> close menu restores playing -> dead direction produces ZERO rumbles
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    assert not dualsense.rumble_enabled and not settings.rumble_enabled and menu.is_open
    mock_ctrl.rumbles.clear()

    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_B),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    assert not menu.is_open and host.get_exposed("player_1").name == "playing"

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
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert mock_ctrl.rumbles == []

    # 5. Re-open menu, toggle rumble back ON -> dead direction blocked by Host gate -> rumbles (0.6, 0.8, 120)
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    assert menu.selected == 3
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    assert menu.selected == 2
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    assert dualsense.rumble_enabled and settings.rumble_enabled
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_B),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert mock_ctrl.rumbles == [(0.6, 0.8, 120)]

    # 6. Menu restart resets board & closes menu
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_DOWN),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    assert menu.selected == 1
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert not menu.is_open and game.score == 0 and game.moves == 0

    # 7. Game Over exposes only ["restart"] and pressing × directly restarts
    game.game_over = True
    game.sync_exposed(host)
    assert host.get_exposed("player_1").actions == ("restart",)
    _draw_board(pygame, surface, board_rect, game.gj_state(), game.phase, "gui", dualsense, None, menu, fonts, pygame.time.get_ticks())
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    game.step_gj(host)
    assert not menu.is_open and not game.game_over

    # 8. Menu quit sets quit_requested
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_DPAD_UP),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    _dispatch_controller_event(
        _Event(pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLER_BUTTON_A),
        game, host, dualsense, menu, game.phase in ("game_over", "won"),
    )
    assert menu.quit_requested is True and not menu.is_open

    # 9. Verify assist mode emits menu focus ONLY when paused + render watch/assist views
    assist_settings = GameSettings()
    assist_game = Board2048(seed=2048, settings=assist_settings, allow_settings=True)
    assist_host = GameJackInHost()
    assist_pad = DualSenseBackend(assist_host, actor="player_1", settings=assist_settings)
    assist_pad._controller = mock_ctrl
    assist_menu = PauseMenu()
    assist_game.attach_gj(assist_host, allowed_backends="any")
    assert "menu" not in assist_game.gj_state() and "settings" in assist_game.gj_state()
    assist_menu.open()
    assist_game.set_paused(assist_host, True, menu_focus=assist_menu.focus_payload(assist_pad))
    assert assist_game.gj_state()["menu"]["selected"] == 0
    _draw_board(pygame, surface, board_rect, assist_game.gj_state(), assist_game.phase, "assist", assist_pad, "ws://127.0.0.1:8765", assist_menu, fonts, pygame.time.get_ticks())
    _draw_board(pygame, surface, board_rect, game.gj_state(), "playing", "watch", None, "ws://127.0.0.1:8765", PauseMenu(), fonts, pygame.time.get_ticks())

    # 10. ThreadedAgentBackend smoke start/stop on ephemeral port
    bridge = ThreadedAgentBackend(AgentBackend(assist_host, game_name="2048", port=0))
    bound = bridge.start()
    assert bound > 0
    bridge.flush_outbound()
    bridge.stop()

    dualsense.close()
    pygame.quit()
    print(
        "SELF-TEST PASSED: modes=gui/headless/watch/assist, ax_gate=ok, paused_gate=ok, "
        "assist_menu_focus=ok, seq_advance=ok, rumble_toggle=ok, "
        "blocked_gate_rumble=(0.6, 0.8, 120), menu_quit=ok, threaded_ws=ok"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="GameJack v2 2048 (gui / headless / watch / assist)")
    parser.add_argument(
        "--mode",
        choices=("gui", "headless", "watch", "assist"),
        default="gui",
        help="Runtime mode (default: gui)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="WebSocket bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="WebSocket bind port (default: 8765)")
    parser.add_argument(
        "--origin",
        action="append",
        default=[],
        help="Allowed browser Origin header (repeatable)",
    )
    parser.add_argument("--seed", type=int, default=None, help="Optional RNG seed")
    parser.add_argument("--self-test", action="store_true", help="Run headless verification and exit")
    args = parser.parse_args()

    if args.self_test:
        return _run_self_test()

    if args.mode == "headless":
        return asyncio.run(_run_headless(args.host, args.port, args.origin, args.seed))

    return _run_windowed(args.mode, args.host, args.port, args.origin, args.seed)


if __name__ == "__main__":
    raise SystemExit(main())
