"""Conformance and behavior tests for GameJack In kernel (`gamejack`)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any

import jsonschema

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_2048 = REPO_ROOT / "examples" / "2048"
if str(EXAMPLES_2048) not in sys.path:
    sys.path.insert(0, str(EXAMPLES_2048))

from board_2048 import Board2048  # noqa: E402
from gamejack import ActorSpec, GameJackInHost  # noqa: E402

SCHEMA_PATH = REPO_ROOT / "spec" / "schema" / "protocol.schema.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


class _FakeClock:
    def __init__(self, start_ms: int = 1000) -> None:
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, delta_ms: int) -> None:
        self.now_ms += delta_ms


class _FakeLocalBackend:
    def __init__(self) -> None:
        self.resets: list[tuple[str, str]] = []

    def on_reset_signal(self, actor: str, action: str) -> None:
        self.resets.append((actor, action))


def _base_action_defs() -> dict[str, dict[str, Any]]:
    return {
        "combat.attack": {
            "kind": "act",
            "strict_seq": True,
            "description": "用剑攻击目标敌人",
            "params": {
                "type": "object",
                "required": ["target"],
                "properties": {
                    "target": {
                        "type": "object",
                        "required": ["id"],
                        "properties": {"id": {"type": "string", "minLength": 1}},
                    },
                    "power": {"type": "integer", "minimum": 1, "maximum": 10},
                },
            },
        },
        "save.delete": {
            "kind": "act",
            "destructive": True,
            "description": "永久删除当前存档，不可恢复",
            "params": {"type": "object", "properties": {}},
        },
        "combat.aim": {
            "kind": "signal",
            "mode": "state",
            "value_type": "bool",
            "default": False,
            "max_ttl_ms": 200,
            "description": "按住瞄准：true 表示正在瞄准，false 表示松开结束瞄准",
        },
        "locomotion.move": {
            "kind": "signal",
            "mode": "state",
            "value_type": "vec2",
            "default": [0.0, 0.0],
            "max_ttl_ms": 500,
            "description": "移动摇杆，分量范围 -1 到 1，[向右为正, 向前为正]",
        },
        "camera.look": {
            "kind": "signal",
            "mode": "delta",
            "value_type": "vec2",
            "description": "视角增量，单位为度，[向右为正, 向上为正]",
        },
        "locomotion.move_to": {
            "kind": "goal",
            "strict_seq": True,
            "description": "寻路移动到目标坐标",
            "params": {
                "type": "object",
                "required": ["x", "y"],
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                },
            },
        },
    }


def _assert_wire_valid(host: GameJackInHost, *, force_warns: bool = False) -> list[dict[str, Any]]:
    records = host.drain_outbound(force_warns=force_warns)
    msgs = [r.message for r in records]
    for msg in msgs:
        jsonschema.validate(msg, SCHEMA)
    return msgs


class TestInKernel(unittest.TestCase):
    def test_action_def_validation(self) -> None:
        host = GameJackInHost()
        # Missing description
        with self.assertRaises(ValueError):
            host.register_actions({"a": {"kind": "act", "params": {"type": "object", "properties": {}}}})
        # Act missing params
        with self.assertRaises(ValueError):
            host.register_actions({"a": {"kind": "act", "description": "do a"}})
        # Signal with params
        with self.assertRaises(ValueError):
            host.register_actions(
                {
                    "s": {
                        "kind": "signal",
                        "mode": "state",
                        "value_type": "bool",
                        "description": "hold",
                        "params": {"type": "object"},
                    }
                }
            )
        # State signal missing both default and value_type
        with self.assertRaises(ValueError):
            host.register_actions({"s": {"kind": "signal", "mode": "state", "description": "x"}})
        # Bool hold signal with default=True
        with self.assertRaises(ValueError):
            host.register_actions(
                {
                    "s": {
                        "kind": "signal",
                        "mode": "state",
                        "value_type": "bool",
                        "default": True,
                        "description": "hold",
                    }
                }
            )
        # Disallowed JSON Schema keyword in params
        with self.assertRaises(ValueError):
            host.register_actions(
                {
                    "a": {
                        "kind": "act",
                        "description": "bad schema",
                        "params": {"type": "object", "oneOf": [{"type": "object"}]},
                    }
                }
            )

    def test_params_recursive_additional_properties_default_false(self) -> None:
        clock = _FakeClock()
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(_base_action_defs())
        host.declare_actors([ActorSpec("p1")])
        seq = host.set_exposed("p1", "combat", ["combat.attack"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)
        _ = _assert_wire_valid(host)

        # Extra field inside nested `target` must fail even though additionalProperties was omitted
        host.submit_network_message(
            "c1",
            {
                "type": "act",
                "id": "r1",
                "action": "combat.attack",
                "params": {"target": {"id": "e1", "extra": 123}},
                "state_seq": seq,
            },
        )
        host.tick(16)
        msgs = _assert_wire_valid(host)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["ok"], False)
        self.assertEqual(msgs[0]["code"], "invalid_params")
        self.assertEqual(msgs[0]["param_path"], "params.target.extra")
        self.assertEqual(host.poll_acts("p1"), [])

    def test_per_actor_seq_isolation_and_strict_seq_recovery(self) -> None:
        host = GameJackInHost()
        host.register_actions(_base_action_defs())
        host.declare_actors([ActorSpec("p1"), ActorSpec("p2")])
        seq1 = host.set_exposed("p1", "combat", ["combat.attack"])
        seq2 = host.set_exposed("p2", "combat", ["combat.attack"])
        self.assertEqual(seq1, 1)
        self.assertEqual(seq2, 1)

        # Advancing p1 must NOT advance p2
        seq1_b = host.set_exposed("p1", "combat_v2", ["combat.attack"])
        self.assertEqual(seq1_b, 2)
        self.assertEqual(host.get_current_seq("p2"), 1)

        host.attach_connection("c1", ["p1", "p2"])
        host.tick(16)

        # p1 sends stale seq 1 -> rejected with current_seq: 2
        host.submit_network_message(
            "c1",
            {
                "type": "act",
                "actor": "p1",
                "id": "r1",
                "action": "combat.attack",
                "params": {"target": {"id": "e1"}},
                "state_seq": 1,
            },
        )
        # p2 sends seq 1 -> accepted!
        host.submit_network_message(
            "c1",
            {
                "type": "act",
                "actor": "p2",
                "id": "r2",
                "action": "combat.attack",
                "params": {"target": {"id": "e1"}},
                "state_seq": 1,
            },
        )
        host.tick(16)
        msgs = _assert_wire_valid(host)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["actor"], "p1")
        self.assertEqual(msgs[0]["code"], "seq_stale")
        self.assertEqual(msgs[0]["current_seq"], 2)
        self.assertEqual(len(host.poll_acts("p1")), 0)
        self.assertEqual(len(host.poll_acts("p2")), 1)

    def test_destructive_default_gate_and_not_controllable_recovery(self) -> None:
        host = GameJackInHost()
        host.register_actions(_base_action_defs())
        host.declare_actors([ActorSpec("p1")])
        with self.assertRaises(ValueError):
            host.set_exposed("p1", "menu", ["save.delete"])

        host.set_exposed("p1", "combat", ["combat.attack"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        host.submit_network_message(
            "c1",
            {"type": "act", "id": "r_del", "action": "save.delete", "params": {}},
        )
        host.tick(16)
        msgs = _assert_wire_valid(host)
        self.assertEqual(msgs[0]["code"], "not_controllable")
        self.assertEqual(msgs[0]["exposed_name"], "combat")
        self.assertEqual(msgs[0]["actions"], ["combat.attack"])

    def test_signal_ttl_truncation_revoke_delta_and_local_backend_parity(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(_base_action_defs())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "combat", ["combat.aim", "locomotion.move", "camera.look"])
        local_cb = _FakeLocalBackend()
        host.attach_connection("c1", ["p1"])
        host.bind_local_device("p1", local_cb)
        host.tick(16)

        # Network bool hold with ttl_ms > max_ttl_ms (200) -> silently truncated, NO warn
        host.submit_network_message(
            "c1",
            {"type": "signal", "action": "combat.aim", "value": True, "ttl_ms": 9999},
        )
        # Multiple deltas in same tick -> all preserved in order
        host.submit_network_message("c1", {"type": "signal", "action": "camera.look", "value": [1.0, 2.0]})
        host.submit_network_message("c1", {"type": "signal", "action": "camera.look", "value": [3.0, -1.0]})
        # Delta with ttl_ms -> warn invalid_params (param_path="ttl_ms")
        host.submit_network_message(
            "c1",
            {"type": "signal", "action": "camera.look", "value": [1.0, 1.0], "ttl_ms": 100},
        )
        host.tick(16)
        msgs = _assert_wire_valid(host, force_warns=True)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["type"], "warn")
        self.assertEqual(msgs[0]["code"], "invalid_params")
        self.assertEqual(msgs[0]["param_path"], "ttl_ms")

        self.assertIs(host.get_signal_state("p1", "combat.aim"), True)
        self.assertTrue(host.is_just_pressed("p1", "combat.aim"))
        self.assertFalse(host.is_just_released("p1", "combat.aim"))
        self.assertEqual(host.consume_deltas("p1", "camera.look"), [[1.0, 2.0], [3.0, -1.0]])

        # Advance past truncated max_ttl_ms (200ms) -> zeroes to False & SUPPRESSES is_just_released (Q1)
        clock.advance(250)
        host.tick(16)
        self.assertIs(host.get_signal_state("p1", "combat.aim"), False)
        self.assertFalse(host.is_just_released("p1", "combat.aim"))
        self.assertIn(("p1", "combat.aim"), local_cb.resets)

        # Explicit release (value=False / ttl_ms<=0) STILL fires is_just_released
        host.submit_network_message("c1", {"type": "signal", "action": "combat.aim", "value": True, "ttl_ms": 200})
        host.tick(16)
        self.assertTrue(host.is_just_pressed("p1", "combat.aim"))
        host.submit_network_message("c1", {"type": "signal", "action": "combat.aim", "ttl_ms": 0})
        host.tick(16)
        self.assertIs(host.get_signal_state("p1", "combat.aim"), False)
        self.assertTrue(host.is_just_released("p1", "combat.aim"))

        # Local physical device hold does NOT expire by lease
        local_cb.resets.clear()
        host.submit_local_signal("p1", "combat.aim", True)
        host.tick(16)
        self.assertIs(host.get_signal_state("p1", "combat.aim"), True)
        clock.advance(10_000)
        host.tick(16)
        self.assertIs(host.get_signal_state("p1", "combat.aim"), True)

        # Game rule reset_signal zeroes immediately and notifies local backend (clears Toggle)
        host.reset_signal("p1", "combat.aim")
        self.assertIs(host.get_signal_state("p1", "combat.aim"), False)
        self.assertEqual(local_cb.resets, [("p1", "combat.aim")])

        # Unbind local device zeroes any held signal
        host.submit_local_signal("p1", "combat.aim", True)
        host.tick(16)
        self.assertIs(host.get_signal_state("p1", "combat.aim"), True)
        host.unbind_local_device("p1")
        host.tick(16)
        self.assertIs(host.get_signal_state("p1", "combat.aim"), False)

    def test_goal_lifecycle_cancel_exempt_from_exposed_and_dedup_replay(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock, dedup_window_ms=500)
        host.register_actions(_base_action_defs())
        host.declare_actors([ActorSpec("p1")])
        seq = host.set_exposed("p1", "explore", ["locomotion.move_to"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        # Start goal
        host.submit_network_message(
            "c1",
            {
                "type": "goal.start",
                "id": "r_g1",
                "goal_id": "g1",
                "action": "locomotion.move_to",
                "params": {"x": 10, "y": 5},
                "state_seq": seq,
            },
        )
        host.tick(16)
        starts = host.poll_goal_starts("p1")
        self.assertEqual(len(starts), 1)
        host.emit_ack("p1", "r_g1", ok=True)
        msgs = _assert_wire_valid(host)
        self.assertEqual(msgs[0]["goal_id"], "g1")
        self.assertEqual(msgs[0]["goal_status"], "running")

        # Remove locomotion.move_to from exposed -> running goal must NOT be auto-cancelled
        host.set_exposed("p1", "cutscene", [])
        self.assertIsNotNone(host.get_goal("p1", "g1"))
        self.assertEqual(host.get_goal("p1", "g1").status, "running")  # type: ignore[union-attr]

        # Even past dedup window (500ms), resending same (id, goal_id) returns running
        clock.advance(2000)
        host.submit_network_message(
            "c1",
            {
                "type": "goal.start",
                "id": "r_g1",
                "goal_id": "g1",
                "action": "locomotion.move_to",
                "params": {"x": 10, "y": 5},
                "state_seq": 999,
            },
        )
        host.tick(16)
        msgs = _assert_wire_valid(host)
        self.assertEqual(msgs[0]["goal_status"], "running")

        # New id reusing running goal_id -> id_conflict without goal_status
        host.submit_network_message(
            "c1",
            {
                "type": "goal.start",
                "id": "r_g1_dup",
                "goal_id": "g1",
                "action": "locomotion.move_to",
                "params": {"x": 10, "y": 5},
                "state_seq": host.get_current_seq("p1"),
            },
        )
        host.tick(16)
        msgs = _assert_wire_valid(host)
        self.assertEqual(msgs[0]["code"], "id_conflict")
        self.assertNotIn("goal_status", msgs[0])

        # goal.cancel is EXEMPT from exposed gate (currently empty!) and strict_seq
        host.submit_network_message("c1", {"type": "goal.cancel", "id": "r_c1", "goal_id": "g1"})
        host.tick(16)
        cancels = host.poll_goal_cancels("p1")
        self.assertEqual(len(cancels), 1)
        host.complete_goal("p1", "g1", "cancelled", reason="user_abort")
        host.emit_ack("p1", "r_c1", ok=True)
        msgs = _assert_wire_valid(host)
        self.assertEqual([m["type"] for m in msgs], ["goal_event", "ack"])
        self.assertEqual(msgs[1]["goal_status"], "cancelled")
        self.assertEqual(msgs[1]["reason"], "user_abort")

        # Cancel non-existent goal -> ok: true, code: "noop", no goal_status
        host.submit_network_message("c1", {"type": "goal.cancel", "id": "r_noop", "goal_id": "no_such"})
        host.tick(16)
        msgs = _assert_wire_valid(host)
        self.assertEqual(msgs[0]["ok"], True)
        self.assertEqual(msgs[0]["code"], "noop")
        self.assertNotIn("goal_status", msgs[0])

    def test_2048_integration_with_in_host(self) -> None:
        game = Board2048(seed=2048)
        game.board = [
            [0, 2, 0, 0],
            [0, 0, 4, 0],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
        ]
        host = GameJackInHost()
        game.attach_gj(host)

        host.attach_connection("c1", ["player_1"])
        game.step_gj(host)
        msgs = _assert_wire_valid(host)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["type"], "frame")
        self.assertEqual(msgs[0]["exposed"]["name"], "playing")
        self.assertIn("restart", msgs[0]["exposed"]["actions"])
        seq1 = msgs[0]["seq"]

        # Valid move advances current_seq even when exposed action set stays identical
        host.submit_network_message(
            "c1",
            {"type": "act", "id": "m1", "action": "left", "params": {}, "state_seq": seq1},
        )
        game.step_gj(host)
        msgs = _assert_wire_valid(host)
        self.assertEqual([m["type"] for m in msgs], ["ack", "frame"])
        self.assertTrue(msgs[0]["ok"])
        self.assertEqual(msgs[1]["state"]["moves"], 1)
        self.assertGreater(msgs[1]["seq"], seq1)

        # Duplicate m1 replay must NOT increment moves again
        host.submit_network_message(
            "c1",
            {"type": "act", "id": "m1", "action": "left", "params": {}, "state_seq": seq1},
        )
        game.step_gj(host)
        msgs = _assert_wire_valid(host)
        self.assertEqual([m["type"] for m in msgs], ["ack"])
        self.assertEqual(game.moves, 1)

        # Dead direction is rejected by Host gate with legal directions recovery list
        game.board = [
            [4, 8, 16, 32],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
        ]
        game.sync_exposed(host)
        cur_seq = host.get_current_seq("player_1")
        legal = list(host.get_exposed("player_1").actions)
        self.assertNotIn("up", legal)
        host.submit_network_message(
            "c1",
            {"type": "act", "id": "m_dead", "action": "up", "params": {}, "state_seq": cur_seq},
        )
        game.step_gj(host)
        msgs = _assert_wire_valid(host)
        self.assertEqual(msgs[0]["code"], "not_controllable")
        self.assertEqual(msgs[0]["exposed_name"], "playing")
        self.assertEqual(msgs[0]["actions"], legal)

        # Force game_over -> gate narrows to ["restart"] and blocks "left"
        game.game_over = True
        game.sync_exposed(host)
        new_seq = host.get_current_seq("player_1")
        host.submit_network_message(
            "c1",
            {"type": "act", "id": "m2", "action": "left", "params": {}, "state_seq": new_seq},
        )
        game.step_gj(host)
        msgs = _assert_wire_valid(host)
        self.assertEqual(msgs[0]["code"], "not_controllable")
        self.assertEqual(msgs[0]["exposed_name"], "game_over")
        self.assertEqual(msgs[0]["actions"], ["restart"])


if __name__ == "__main__":
    unittest.main()
