"""DualSense UX Backend for GameJack v2 using SDL2 GameController API (`pygame-ce`).

Bindings (minimal UX layer):
- D-pad (Up / Down / Left / Right) -> `up` / `down` / `left` / `right` act (or menu nav)
- Cross `×` (`CONTROLLER_BUTTON_A`) -> open menu during active play, confirm in menu,
  or direct `restart` after game over / win
- Circle `○` / Options (`CONTROLLER_BUTTON_B` / `CONTROLLER_BUTTON_START`) -> close/open menu
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pygame
import pygame._sdl2.controller as sdl_controller

from gamejack.v2 import GameJackInHost

_DPAD_DIRS: dict[int, str] = {
    pygame.CONTROLLER_BUTTON_DPAD_UP: "up",
    pygame.CONTROLLER_BUTTON_DPAD_DOWN: "down",
    pygame.CONTROLLER_BUTTON_DPAD_LEFT: "left",
    pygame.CONTROLLER_BUTTON_DPAD_RIGHT: "right",
}


class DualSenseBackend:
    """Local UX Backend connecting a DualSense (or any SDL2 GameController) to Host."""

    def __init__(
        self,
        host: GameJackInHost,
        actor: str = "player_1",
        *,
        settings: Any | None = None,
        blocked_haptic: tuple[float, float, int] = (0.6, 0.8, 120),
    ) -> None:
        self._host = host
        self._actor = actor
        self._settings = settings
        self._rumble_enabled: bool = True
        self._blocked_haptic = blocked_haptic
        self._controller: Any | None = None
        self.last_rumble_ticks: int = -1

    @property
    def rumble_enabled(self) -> bool:
        if self._settings is not None:
            return bool(self._settings.rumble_enabled)
        return self._rumble_enabled

    @rumble_enabled.setter
    def rumble_enabled(self, value: bool) -> None:
        if self._settings is not None:
            self._settings.rumble_enabled = bool(value)
        else:
            self._rumble_enabled = bool(value)

    @property
    def connected_name(self) -> str | None:
        if self._controller is None:
            return None
        return getattr(self._controller, "name", "Controller")

    def set_rumble_enabled(self, enabled: bool) -> None:
        """Enable or disable controller rumble; stops active vibration immediately when disabled."""
        self.rumble_enabled = bool(enabled)
        if not self.rumble_enabled:
            self.on_clear_haptics(self._actor)

    def toggle_rumble(self) -> bool:
        """Toggle rumble on/off and return the new state."""
        self.set_rumble_enabled(not self.rumble_enabled)
        return self.rumble_enabled

    def trigger_restart(self) -> None:
        """Submit a `restart` act to the Host."""
        self._host.submit_local_act(self._actor, "restart", {})

    def init_controller(self) -> None:
        """Initialize SDL2 controller subsystem and attach the first controller if present."""
        if not sdl_controller.get_init():
            sdl_controller.init()
        count = sdl_controller.get_count()
        for idx in range(count):
            if sdl_controller.is_controller(idx):
                self._attach_index(idx)
                break

    def _attach_index(self, device_index: int) -> None:
        try:
            ctrl = sdl_controller.Controller(device_index)
        except Exception:
            return
        self._controller = ctrl
        self._host.bind_local_device(self._actor, self)

    def handle_event(
        self,
        event: Any,
        *,
        menu_open: bool = False,
        direct_restart: bool = False,
        allow_gameplay: bool = True,
        on_open_menu: Callable[[], None] | None = None,
        on_menu_nav: Callable[[str], None] | None = None,
        on_menu_confirm: Callable[[], None] | None = None,
        on_menu_close: Callable[[], None] | None = None,
    ) -> None:
        """Process pygame SDL2 controller hot-plug and button events."""
        etype = event.type

        if etype == pygame.CONTROLLERDEVICEADDED:
            if self._controller is None and sdl_controller.is_controller(event.device_index):
                self._attach_index(event.device_index)
            return

        if etype == pygame.CONTROLLERDEVICEREMOVED:
            if self._controller is not None and event.instance_id == self._controller.id:
                self._detach_current()
            return

        if etype == pygame.CONTROLLERBUTTONDOWN:
            if self._controller is None:
                return
            ctrl_id = getattr(self._controller, "id", None)
            if ctrl_id is not None and getattr(event, "instance_id", ctrl_id) != ctrl_id:
                return

            button = event.button
            if menu_open:
                if button in _DPAD_DIRS:
                    if on_menu_nav is not None:
                        on_menu_nav(_DPAD_DIRS[button])
                elif button == pygame.CONTROLLER_BUTTON_A:
                    if on_menu_confirm is not None:
                        on_menu_confirm()
                elif button in (pygame.CONTROLLER_BUTTON_B, pygame.CONTROLLER_BUTTON_START):
                    if on_menu_close is not None:
                        on_menu_close()
                return

            if button in _DPAD_DIRS:
                if allow_gameplay:
                    self._host.submit_local_act(self._actor, _DPAD_DIRS[button], {})
            elif button == pygame.CONTROLLER_BUTTON_A:
                if allow_gameplay and direct_restart:
                    self.trigger_restart()
                elif on_open_menu is not None:
                    on_open_menu()
            elif button == pygame.CONTROLLER_BUTTON_START:
                if on_open_menu is not None:
                    on_open_menu()

    def _detach_current(self) -> None:
        ctrl = self._controller
        self._controller = None
        if ctrl is not None:
            try:
                ctrl.quit()
            except Exception:
                pass
        self._host.unbind_local_device(self._actor, reason="disconnected")

    # ── Host callbacks (LocalBackendCallback + haptics + gate rejection) ─

    def on_reset_signal(self, actor: str, action: str) -> None:
        _ = (actor, action)

    def on_local_rejected(self, actor: str, action: str, code: str) -> None:
        """Rumble when Host gate blocks a dead direction during active gameplay."""
        if (
            code == "not_controllable"
            and action in ("up", "down", "left", "right")
            and self._host.get_exposed(actor).name == "playing"
        ):
            self.on_haptic_pulse(actor, *self._blocked_haptic)

    def on_haptic_pulse(
        self,
        actor: str,
        low_freq: float,
        high_freq: float,
        duration_ms: int,
    ) -> None:
        _ = actor
        if not self.rumble_enabled or self._controller is None:
            return
        try:
            self._controller.rumble(low_freq, high_freq, duration_ms)
        except Exception:
            pass
        if pygame.get_init():
            self.last_rumble_ticks = pygame.time.get_ticks()

    def on_clear_haptics(self, actor: str) -> None:
        _ = actor
        if self._controller is None:
            return
        try:
            self._controller.rumble(0.0, 0.0, 0)
        except Exception:
            pass

    def close(self) -> None:
        """Release attached controller cleanly."""
        if self._controller is not None:
            ctrl = self._controller
            self._controller = None
            try:
                ctrl.quit()
            except Exception:
                pass
