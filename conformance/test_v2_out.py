"""Conformance and behavior tests for GameJack v2 Out pipeline & haptic bypass."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any

import jsonschema

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_2048_V2 = REPO_ROOT / "examples" / "2048_v2"
if str(EXAMPLES_2048_V2) not in sys.path:
    sys.path.insert(0, str(EXAMPLES_2048_V2))

from board_2048 import Board2048  # noqa: E402
from gamejack.v2 import ActorSpec, GameJackInHost, OutPipeline  # noqa: E402

SCHEMA_PATH = REPO_ROOT / "v2" / "schema" / "protocol.schema.json"
V2_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


class _FakeClock:
    def __init__(self, start_ms: int = 1000) -> None:
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, delta_ms: int) -> None:
        self.now_ms += delta_ms


class _FakeGamepadBackend:
    def __init__(self) -> None:
        self.resets: list[tuple[str, str]] = []
        self.haptics: list[tuple[str, float, float, int]] = []
        self.cleared: list[str] = []

    def on_reset_signal(self, actor: str, action: str) -> None:
        self.resets.append((actor, action))

    def on_haptic_pulse(
        self,
        actor: str,
        low_freq: float,
        high_freq: float,
        duration_ms: int,
    ) -> None:
        self.haptics.append((actor, low_freq, high_freq, duration_ms))

    def on_clear_haptics(self, actor: str) -> None:
        self.cleared.append(actor)


def _assert_wire_valid(records: list[Any]) -> list[dict[str, Any]]:
    msgs = [r.message for r in records]
    for msg in msgs:
        jsonschema.validate(msg, V2_SCHEMA)
    return msgs


class TestV2OutPipeline(unittest.TestCase):
    def test_frame_coalescing_preserves_non_frames(self) -> None:
        out = OutPipeline()
        # Multiple unsent frames -> only the latest is emitted
        out.enqueue_frame(
            "c1",
            {
                "type": "frame",
                "actor": "p1",
                "seq": 1,
                "exposed": {"name": "playing", "actions": ["move"]},
                "state": {"step": 1},
            },
        )
        out.enqueue_frame(
            "c1",
            {
                "type": "frame",
                "actor": "p1",
                "seq": 2,
                "exposed": {"name": "playing", "actions": ["move"]},
                "state": {"step": 2},
            },
        )
        out.enqueue_error("c1", {"type": "error", "code": "malformed"}, actor="p1")
        out.enqueue_frame(
            "c1",
            {
                "type": "frame",
                "actor": "p1",
                "seq": 3,
                "exposed": {"name": "playing", "actions": ["move"]},
                "state": {"step": 3},
            },
        )

        # Reject regressive seq against pending frame
        with self.assertRaises(ValueError):
            out.enqueue_frame(
                "c1",
                {
                    "type": "frame",
                    "actor": "p1",
                    "seq": 2,
                    "exposed": {"name": "playing", "actions": ["move"]},
                    "state": {"step": 2},
                },
            )

        msgs = _assert_wire_valid(out.flush(now_ms=1000))
        self.assertEqual([m["type"] for m in msgs], ["error", "frame"])
        self.assertEqual(msgs[1]["seq"], 3)
        self.assertEqual(msgs[1]["state"], {"step": 3})

        # Reject regressive seq against already flushed frame
        with self.assertRaises(ValueError):
            out.enqueue_frame(
                "c1",
                {
                    "type": "frame",
                    "actor": "p1",
                    "seq": 2,
                    "exposed": {"name": "playing", "actions": ["move"]},
                    "state": {"step": 2},
                },
            )

    def test_ack_and_terminal_goal_event_ordering_barrier(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(
            {
                "move": {
                    "kind": "act",
                    "description": "move",
                    "params": {"type": "object", "properties": {}},
                },
                "walk_to": {
                    "kind": "goal",
                    "description": "walk",
                    "params": {"type": "object", "properties": {}},
                },
            }
        )
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "playing", ["move", "walk_to"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        # Stale frame before ack -> dropped by ack barrier
        host.submit_network_message("c1", {"type": "act", "id": "r1", "action": "move", "params": {}})
        host.tick(16)
        _ = host.poll_acts("p1")
        host.emit_frame("p1", {"v": "stale_before_ack"})
        host.emit_ack("p1", "r1", ok=True)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual([m["type"] for m in msgs], ["ack"])

        # After ack, new frame follows strictly after ack
        host.submit_network_message("c1", {"type": "act", "id": "r2", "action": "move", "params": {}})
        host.tick(16)
        _ = host.poll_acts("p1")
        host.emit_frame("p1", {"v": "stale_before_r2"})
        host.emit_ack("p1", "r2", ok=True)
        host.emit_frame("p1", {"v": "after_r2"})
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual([m["type"] for m in msgs], ["ack", "frame"])
        self.assertEqual(msgs[1]["state"], {"v": "after_r2"})

        # Goal progress (running) does NOT drop pending frame
        host.submit_network_message(
            "c1",
            {"type": "goal.start", "id": "g_req", "goal_id": "g1", "action": "walk_to", "params": {}},
        )
        host.tick(16)
        _ = host.poll_goal_starts("p1")
        host.emit_ack("p1", "g_req", ok=True)
        _ = _assert_wire_valid(host.drain_outbound())

        host.emit_frame("p1", {"v": "keep_me"})
        host.emit_goal_progress("p1", "g1", 0.5)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual([m["type"] for m in msgs], ["goal_event", "frame"])
        self.assertEqual(msgs[0]["status"], "running")
        self.assertEqual(msgs[0]["progress"], 0.5)
        self.assertEqual(msgs[1]["state"], {"v": "keep_me"})

        # Terminal goal_event DOES drop older unsent frame
        host.emit_frame("p1", {"v": "stale_before_terminal"})
        host.complete_goal("p1", "g1", "succeeded")
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual([m["type"] for m in msgs], ["goal_event"])
        self.assertEqual(msgs[0]["status"], "succeeded")

    def test_warn_1000ms_aggregation_window(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock, warn_window_ms=1000)
        host.register_actions(
            {
                "move": {
                    "kind": "signal",
                    "mode": "state",
                    "value_type": "number",
                    "default": 0,
                    "description": "speed",
                }
            }
        )
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "playing", ["move"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        # Two invalid signals across two ticks within 1000ms -> not emitted yet
        host.submit_network_message("c1", {"type": "signal", "action": "move", "value": "bad", "ttl_ms": 100})
        host.tick(16)
        self.assertEqual(host.drain_outbound(), [])

        clock.advance(400)
        host.submit_network_message("c1", {"type": "signal", "action": "move", "value": "bad", "ttl_ms": 100})
        host.tick(16)
        self.assertEqual(host.drain_outbound(), [])

        # Advance past 1000ms -> single aggregated warn with count=2
        clock.advance(650)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["type"], "warn")
        self.assertEqual(msgs[0]["count"], 2)
        self.assertEqual(msgs[0]["code"], "invalid_params")
        self.assertEqual(msgs[0]["param_path"], "value")

    def test_player_state_isolation_guard_and_deadline_remaining(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(
            {
                "move": {
                    "kind": "act",
                    "description": "move",
                    "params": {"type": "object", "properties": {}},
                }
            }
        )
        host.declare_actors([ActorSpec("p1")])
        with self.assertRaises(ValueError):
            host.set_exposed("p1", "BadCamelCase", ["move"])

        host.set_exposed("p1", "timed_turn", ["move"], deadline_ms=5000)
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        for bad_state in (
            {"seed": 42},
            {"god_view": True},
            {"debug_hp": 100},
            {"nested": {"_internal_ptr": "0x123"}},
            {"items": [{"debug_id": 1}]},
        ):
            with self.assertRaises(ValueError):
                host.emit_frame("p1", bad_state)

        # Untrusted subtree allows arbitrary user keys
        clock.advance(1200)
        host.emit_frame("p1", {"ok": True, "untrusted": {"chat": "hi", "seed": "user_text"}})
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["exposed"]["deadline_ms"], 3800)

    def test_haptic_bypass_routes_only_to_ux(self) -> None:
        host = GameJackInHost()
        host.declare_actors([ActorSpec("p1")])
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        # Only AX Agent attached -> silently ignored, nothing queued on wire
        host.trigger_haptic_pulse("p1", 0.5, 0.8, 100)
        host.clear_haptics("p1")
        self.assertEqual(host.drain_outbound(), [])

        # Attach local UX backend -> receives pulse & clear, still nothing on wire
        pad = _FakeGamepadBackend()
        host.bind_local_device("p1", pad)
        host.tick(16)
        host.trigger_haptic_pulse("p1", 0.2, 0.9, 50)
        host.clear_haptics("p1")
        self.assertEqual(pad.haptics, [("p1", 0.2, 0.9, 50)])
        self.assertEqual(pad.cleared, ["p1"])
        self.assertEqual(host.drain_outbound(), [])

    def test_2048_v2_full_in_out_integration(self) -> None:
        game = Board2048(seed=2048)
        host = GameJackInHost()
        pad = _FakeGamepadBackend()
        rejected: list[tuple[str, str, str]] = []
        pad.on_local_rejected = lambda a, act, code: rejected.append((a, act, code))  # type: ignore[attr-defined]
        game.attach_gj(host)

        # Deterministic board where `left` merges and `up` is dead
        game.board = [
            [2, 2, 0, 0],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
        ]
        game.sync_exposed(host)
        host.attach_connection("c1", ["player_1"])
        host.bind_local_device("player_1", pad)
        game.step_gj(host)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["type"], "frame")
        for redundant_key in ("direction_counts", "last_spawn", "won", "game_over", "settings"):
            self.assertNotIn(redundant_key, msgs[0]["state"])
        seq = msgs[0]["seq"]

        # Valid merge via AX -> ack + frame + merge haptic
        host.submit_network_message(
            "c1",
            {"type": "act", "id": "m_merge", "action": "left", "params": {}, "state_seq": seq},
        )
        game.step_gj(host)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual([m["type"] for m in msgs], ["ack", "frame"])
        self.assertTrue(msgs[0]["ok"])
        self.assertEqual(msgs[1]["state"]["score"], 4)
        self.assertEqual(pad.haptics[-1], ("player_1", 0.3, 0.6, 80))

        # Dead direction blocked by Host gate (not_controllable for AX, on_local_rejected for UX)
        game.board = [
            [4, 8, 16, 32],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
        ]
        game.sync_exposed(host)
        cur_seq = host.get_current_seq("player_1")
        host.submit_network_message(
            "c1",
            {"type": "act", "id": "m_bump", "action": "up", "params": {}, "state_seq": cur_seq},
        )
        host.submit_local_act("player_1", "up", {})
        game.step_gj(host)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual(msgs[0]["type"], "ack")
        self.assertFalse(msgs[0]["ok"])
        self.assertEqual(msgs[0]["code"], "not_controllable")
        self.assertEqual(rejected, [("player_1", "up", "not_controllable")])

        # Game over -> exposed switches to game_over / ["restart"]
        game.board = [
            [2, 4, 2, 4],
            [4, 2, 4, 2],
            [2, 4, 2, 4],
            [4, 2, 4, 2],
        ]
        game.game_over = True
        game.sync_exposed(host)
        host.emit_frame("player_1", game.gj_state())
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual(msgs[-1]["exposed"]["name"], "game_over")
        self.assertEqual(msgs[-1]["exposed"]["actions"], ["restart"])

    def test_2048_v2_assist_mode_set_rumble(self) -> None:
        game = Board2048(seed=2048, allow_settings=True)
        host = GameJackInHost()
        pad = _FakeGamepadBackend()
        game.attach_gj(host)
        host.attach_connection("c1", ["player_1"])
        host.bind_local_device("player_1", pad)
        game.step_gj(host)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertIn("set_rumble", msgs[0]["exposed"]["actions"])
        self.assertEqual(msgs[0]["state"]["settings"], {"rumble": True})

        host.submit_network_message(
            "c1",
            {"type": "act", "id": "s1", "action": "set_rumble", "params": {"enabled": False}},
        )
        game.step_gj(host)
        msgs = _assert_wire_valid(host.drain_outbound())
        self.assertEqual([m["type"] for m in msgs], ["ack", "frame"])
        self.assertTrue(msgs[0]["ok"])
        self.assertFalse(game.settings.rumble_enabled)
        self.assertEqual(pad.cleared, ["player_1"])
        self.assertEqual(msgs[1]["state"]["settings"], {"rumble": False})


if __name__ == "__main__":
    unittest.main()
