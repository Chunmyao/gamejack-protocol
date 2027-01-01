"""Tick-level conformance & edge-case tests for GameJack In protocol v1.4 (Plan B slim core).

Injectable fake clock, zero network, zero sleep.
"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SDK_SRC = _REPO_ROOT / "sdk" / "python" / "src"
if str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

from gamejack.in_processor import (  # noqa: E402
    ActionDef,
    ActorRegistration,
    InProcessor,
)


class FakeClock:
    def __init__(self, start_ms: int = 1_000) -> None:
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, delta_ms: int) -> None:
        self.now_ms += delta_ms


def _default_action_defs() -> dict[str, ActionDef]:
    return {
        "locomotion.move": ActionDef(
            name="locomotion.move",
            kind="signal",
            channel="move",
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=300,
        ),
        "locomotion.move_to": ActionDef(
            name="locomotion.move_to",
            kind="goal",
            channel="move",
            hold_ms=300,
        ),
        "vehicle.throttle": ActionDef(
            name="vehicle.throttle",
            kind="signal",
            channel="throttle",
            mode="absolute",
            default_value=0.0,
            value_type="number",
            hold_ms=300,
        ),
        "camera.look_delta": ActionDef(
            name="camera.look_delta",
            kind="signal",
            channel="aim",
            mode="delta",
            mix="exclusive",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=300,
        ),
        "camera.assist_delta": ActionDef(
            name="camera.assist_delta",
            kind="signal",
            channel="aim",
            mode="delta",
            mix="additive",
            delta_tick_limit=[5.0, 5.0],
            default_value=[0.0, 0.0],
            value_type="vec2",
        ),
        "combat.fire": ActionDef(name="combat.fire", kind="act", channel="fire", hold_ms=300),
        "combat.ping": ActionDef(
            name="combat.ping", kind="act", channel="move", interrupts_goal=False, hold_ms=300
        ),
        "combat.attack": ActionDef(
            name="combat.attack", kind="act", channel="combat", max_seq_lag=2, hold_ms=300
        ),
        "combat.charge_bow": ActionDef(
            name="combat.charge_bow",
            kind="goal",
            channel="combat",
            supports_commit=True,
            max_duration_ms=500,
            hold_ms=300,
        ),
        "ui.confirm": ActionDef(
            name="ui.confirm",
            kind="act",
            channel="ui",
            available_in=["gameplay", "menu", "pause"],
            hold_ms=0,
        ),
        "locomotion.steer_cancel": ActionDef(
            name="locomotion.steer_cancel",
            kind="signal",
            channel="move",
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            on_own_signal="cancel",
            hold_ms=300,
        ),
        "combat.long_hold_move": ActionDef(
            name="combat.long_hold_move",
            kind="signal",
            channel="move",
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=1000,
        ),
        "combat.short_hold_move": ActionDef(
            name="combat.short_hold_move",
            kind="signal",
            channel="move",
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=200,
        ),
        "combat.zero_hold_interrupt": ActionDef(
            name="combat.zero_hold_interrupt",
            kind="act",
            channel="move",
            interrupts_goal=True,
            hold_ms=0,
        ),
    }


def _make_processor(clock: FakeClock | None = None) -> tuple[InProcessor, FakeClock]:
    clk = clock or FakeClock()
    proc = InProcessor(action_defs=_default_action_defs(), clock_ms=clk)
    proc.register_connection("conn_human", 1, [ActorRegistration(actor="human", target="p1", priority=100)])
    proc.register_connection("conn_ai", 1, [ActorRegistration(actor="ai", target="p1", priority=50)])
    return proc, clk


class TestInProcessorV14Core(unittest.TestCase):
    def test_01_human_joystick_overrides_ai_move_to_goal_same_channel(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to", "params": {"x": 10}},
        )
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "move"), "ai")

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 200})
        res = proc.tick(16)
        self.assertTrue(
            any(
                e["goal_id"] == "g1" and e["status"] == "interrupted" and e["reason"] == "slot_override"
                for e in res.goal_events
            )
        )
        self.assertEqual(proc.get_channel_owner("p1", "move"), "human")
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [1.0, 0.0])

    def test_02_shuffled_cross_actor_arrival_order_is_deterministic(self) -> None:
        rng = random.Random(20270101)
        messages: list[tuple[str, dict[str, Any]]] = [
            ("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [0.0, 1.0], "ttl_ms": 200}),
            ("conn_human", {"type": "signal", "action": "locomotion.move", "value": [-1.0, 0.0], "ttl_ms": 200}),
            ("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [1.0, -2.0]}),
            ("conn_human", {"type": "signal", "action": "camera.look_delta", "value": [10.0, 0.5]}),
            ("conn_ai", {"type": "goal.start", "id": "ai_g1", "goal_id": "g_ai", "action": "locomotion.move_to"}),
            ("conn_human", {"type": "act", "id": "h_fire", "action": "combat.fire"}),
        ]
        baseline: dict[str, Any] | None = None
        for _ in range(50):
            shuffled = list(messages)
            rng.shuffle(shuffled)
            proc, _ = _make_processor(FakeClock(5000))
            for conn_id, msg in shuffled:
                proc.enqueue(conn_id, msg)
            res = proc.tick(16)
            snap = {
                "move_val": proc.get_effective_signal("p1", "locomotion.move"),
                "move_owner": proc.get_channel_owner("p1", "move"),
                "aim_owner": proc.get_channel_owner("p1", "aim"),
                "aim_deltas_sum": [
                    sum(v[0] for v in res.applied_deltas.get(("p1", "aim"), [])),
                    sum(v[1] for v in res.applied_deltas.get(("p1", "aim"), [])),
                ],
                "acks": sorted((a["id"], a["ok"], a.get("code")) for a in res.acks),
                "acts": [a["action"] for a in res.applied_acts],
            }
            if baseline is None:
                baseline = snap
            else:
                self.assertEqual(snap, baseline)

        assert baseline is not None
        self.assertEqual(baseline["move_val"], [-1.0, 0.0])
        self.assertEqual(baseline["aim_deltas_sum"], [11.0, -1.5])

    def test_03_same_actor_two_deltas_in_one_tick_applied_once_each(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "camera.look_delta", "value": [3.0, -1.0]})
        proc.enqueue("conn_human", {"type": "signal", "action": "camera.look_delta", "value": [2.0, 4.0]})
        res = proc.tick(16)
        deltas = res.applied_deltas.get(("p1", "aim"), [])
        self.assertEqual(deltas, [[3.0, -1.0], [2.0, 4.0]])

    def test_04_additive_assist_delta_works_when_aim_unowned_without_taking_owner(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [0.0, -2.5]})
        res = proc.tick(16)
        self.assertEqual(res.applied_deltas.get(("p1", "aim"), []), [[0.0, -2.5]])
        self.assertIsNone(proc.get_channel_owner("p1", "aim"))

    def test_05_absolute_zero_from_human_overrides_ai_0_8_then_reverts_after_hold(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.8, "ttl_ms": 1000})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.8)

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.0, "ttl_ms": 100})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "human")
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)

        clk.advance(150)  # ttl expired, inside hold_ms (300ms)
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.8, "ttl_ms": 1000})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "human")
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)

        clk.advance(200)  # past hold_ms -> reverts to AI 0.8
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "ai")
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.8)

    def test_06_disconnect_resets_only_disconnected_actor_and_sets_disconnected_reason(self) -> None:
        proc, _ = _make_processor()
        proc.register_connection("conn_p2", 1, [ActorRegistration(actor="p2_human", target="p2", priority=100)])
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.8, "ttl_ms": 500})
        proc.enqueue("conn_human", {"type": "goal.start", "id": "hg1", "goal_id": "g1", "action": "combat.charge_bow"})
        proc.enqueue("conn_p2", {"type": "signal", "action": "vehicle.throttle", "value": 0.6, "ttl_ms": 500})
        proc.tick(16)

        proc.disconnect("conn_human", 1)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)
        self.assertEqual(proc.get_goal("human", "g1").status, "cancelled")  # type: ignore[union-attr]
        self.assertEqual(proc.get_goal("human", "g1").reason, "disconnected")  # type: ignore[union-attr]
        self.assertEqual(proc.get_effective_signal("p2", "vehicle.throttle"), 0.6)

    def test_07_pause_rejects_gameplay_preserves_goal_and_freezes_max_duration(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g_bow", "action": "combat.charge_bow"})
        proc.tick(16)
        clk.advance(200)
        proc.tick(200)

        proc.set_game_state("pause")
        clk.advance(100)
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 500})
        proc.enqueue("conn_ai", {"type": "act", "id": "r_fire", "action": "combat.fire"})
        proc.enqueue("conn_ai", {"type": "act", "id": "r_ui", "action": "ui.confirm"})
        res_pause = proc.tick(10_000)

        acks = {a["id"]: a for a in res_pause.acks}
        self.assertEqual(acks["r_fire"]["code"], "not_controllable")
        self.assertTrue(acks["r_ui"]["ok"])
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])
        self.assertEqual(proc.get_goal("ai", "g_bow").status, "running")  # type: ignore[union-attr]

        proc.set_game_state("gameplay")
        clk.advance(16)
        proc.tick(100)
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])
        self.assertEqual(proc.get_goal("ai", "g_bow").status, "running")  # type: ignore[union-attr]

    def test_08_resend_executed_act_after_seq_expires_returns_cached_not_seq_stale(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "act", "id": "r_atk", "action": "combat.attack", "state_seq": 1})
        res1 = proc.tick(16)
        self.assertTrue(res1.acks[0]["ok"])

        for _ in range(5):
            clk.advance(16)
            proc.tick(16)

        proc.enqueue("conn_ai", {"type": "act", "id": "r_atk", "action": "combat.attack", "state_seq": 1})
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])
        self.assertEqual(len(res2.applied_acts), 0)

    def test_09_rejected_goal_start_does_not_occupy_goal_id_on_retry(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 100})
        proc.tick(16)

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        res1 = proc.tick(16)
        self.assertEqual(res1.acks[0]["code"], "slot_busy")

        clk.advance(450)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r2", "goal_id": "g1", "action": "locomotion.move_to"})
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])

    def test_10_high_priority_non_interrupting_act_preserves_ai_goal_and_owner(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "a1", "goal_id": "g_move", "action": "locomotion.move_to"})
        proc.tick(16)

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "h_ping", "action": "combat.ping"})
        res = proc.tick(16)
        self.assertTrue(res.acks[0]["ok"])
        self.assertEqual(proc.get_goal("ai", "g_move").status, "running")  # type: ignore[union-attr]
        self.assertEqual(proc.get_channel_owner("p1", "move"), "ai")

    def test_11_id_conflict_and_unauthorized_not_cached(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "act", "actor": "human", "id": "r_spoof", "action": "combat.fire"})
        res1 = proc.tick(16)
        self.assertEqual(res1.acks[0]["code"], "actor_unauthorized")

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "r_spoof", "action": "combat.fire"})
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "r_spoof", "action": "combat.ping"})
        res3 = proc.tick(16)
        self.assertEqual(res3.acks[0]["code"], "id_conflict")

    def test_12_stale_disconnect_generation_ignored(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.9, "ttl_ms": 500})
        proc.tick(16)

        proc.register_connection("conn_human", 2, [ActorRegistration(actor="human", target="p1", priority=100)])
        proc.disconnect("conn_human", 1)
        clk.advance(16)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.9)

    def test_13_goal_commit_merges_params_and_timeout_is_failed(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "r1", "goal_id": "g_bow", "action": "combat.charge_bow", "params": {"dir": [1, 0]}},
        )
        proc.tick(16)
        clk.advance(16)
        proc.enqueue(
            "conn_ai",
            {"type": "goal.commit", "id": "r2", "goal_id": "g_bow", "params": {"release_speed": 1.0}},
        )
        res = proc.tick(16)
        self.assertTrue(res.acks[0]["ok"])
        self.assertEqual(proc.get_goal("ai", "g_bow").params, {"dir": [1, 0], "release_speed": 1.0})  # type: ignore[union-attr]

        # Timeout test
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r3", "goal_id": "g_bow2", "action": "combat.charge_bow"})
        proc.tick(16)
        clk.advance(300)
        proc.tick(300)
        clk.advance(250)
        res2 = proc.tick(250)
        self.assertTrue(
            any(e["goal_id"] == "g_bow2" and e["status"] == "failed" and e["reason"] == "timeout" for e in res2.goal_events)
        )

    def test_14_additive_tick_limit_and_delta_ttl_rejected(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [3.0, 0.0]})
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [4.0, 0.0]})
        res = proc.tick(16)
        self.assertAlmostEqual(sum(d[0] for d in res.applied_deltas.get(("p1", "aim"), [])), 5.0, places=5)

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [1.0, 0.0], "ttl_ms": 100})
        res2 = proc.tick(16)
        self.assertEqual(res2.warnings[0]["code"], "invalid_params")

    def test_15_on_own_signal_ignore_and_cancel(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 200})
        proc.tick(16)
        self.assertEqual(proc.get_goal("ai", "g1").status, "running")  # type: ignore[union-attr]
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.steer_cancel", "value": [0.5, 0.0], "ttl_ms": 200})
        res = proc.tick(16)
        self.assertTrue(any(e["goal_id"] == "g1" and e["status"] == "cancelled" for e in res.goal_events))
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.steer_cancel"), [0.5, 0.0])


class TestInProcessorV14Probes(unittest.TestCase):
    def test_probe_1_suppressed_absolute_zero_stored_so_ai_stops_after_human_releases(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.8, "ttl_ms": 2000})
        proc.tick(16)

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.5, "ttl_ms": 100})
        proc.tick(16)

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.0, "ttl_ms": 2000})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.5)

        clk.advance(450)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)

    def test_probe_2_existing_signal_suppressed_when_owner_starts_goal(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 5000})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [1.0, 0.0])

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])

    def test_probe_3_new_owner_does_not_inherit_previous_owner_longer_hold_ms(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "combat.long_hold_move", "value": [0.0, 1.0], "ttl_ms": 100})
        proc.tick(16)

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "signal", "action": "combat.short_hold_move", "value": [1.0, 0.0], "ttl_ms": 50})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "move"), "human")

        clk.advance(250)  # > 200ms, < 1000ms
        proc.tick(16)
        self.assertIsNone(proc.get_channel_owner("p1", "move"))

    def test_probe_4_same_priority_200_rounds_zero_divergence(self) -> None:
        rng = random.Random(42)
        messages: list[tuple[str, dict[str, Any]]] = [
            ("conn_a", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 200}),
            ("conn_b", {"type": "signal", "action": "locomotion.move", "value": [0.0, 1.0], "ttl_ms": 200}),
            ("conn_a", {"type": "goal.start", "id": "ga1", "goal_id": "g_a", "action": "combat.charge_bow"}),
            ("conn_b", {"type": "goal.start", "id": "gb1", "goal_id": "g_b", "action": "combat.charge_bow"}),
        ]
        baseline: dict[str, Any] | None = None
        for _ in range(200):
            shuffled = list(messages)
            rng.shuffle(shuffled)
            proc = InProcessor(action_defs=_default_action_defs(), clock_ms=FakeClock(2000))
            proc.register_connection("conn_a", 1, [ActorRegistration(actor="ai_alpha", target="p1", priority=50)])
            proc.register_connection("conn_b", 1, [ActorRegistration(actor="ai_beta", target="p1", priority=50)])
            for conn_id, msg in shuffled:
                proc.enqueue(conn_id, msg)
            res = proc.tick(16)
            snap = {
                "move_owner": proc.get_channel_owner("p1", "move"),
                "move_val": proc.get_effective_signal("p1", "locomotion.move"),
                "combat_owner": proc.get_channel_owner("p1", "combat"),
                "acks": sorted((a["id"], a["ok"], a.get("code")) for a in res.acks),
            }
            if baseline is None:
                baseline = snap
            else:
                self.assertEqual(snap, baseline)

    def test_probe_5_zero_hold_act_interrupting_goal_releases_owner(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "a1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "h1", "action": "combat.zero_hold_interrupt"})
        res = proc.tick(16)
        self.assertTrue(res.acks[0]["ok"])
        self.assertIsNone(proc.get_channel_owner("p1", "move"))

    def test_probe_6_unknown_field_does_not_cause_id_conflict_on_retry(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "act", "id": "r_ts", "action": "combat.fire", "ts_ms": 100})
        res1 = proc.tick(16)
        self.assertTrue(res1.acks[0]["ok"])

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "act", "id": "r_ts", "action": "combat.fire", "ts_ms": 200})
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])
        self.assertEqual(len(res2.applied_acts), 0)

    def test_probe_7_pause_preserves_goal_owner_so_ai_cannot_split_ownership(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 5000})
        proc.enqueue("conn_human", {"type": "goal.start", "id": "hg1", "goal_id": "g_h", "action": "locomotion.move_to"})
        proc.tick(16)

        proc.set_game_state("pause")
        clk.advance(16)
        proc.tick(16)
        proc.set_game_state("gameplay")
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 200})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "move"), "human")
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])

    def test_probe_8_goal_start_clears_own_stale_signal_on_cancel(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 5000})
        proc.tick(16)
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.cancel", "id": "r2", "goal_id": "g1"})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])

    def test_probe_9_numeric_normalization_in_dedup_fingerprint(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "act", "id": "r_num", "action": "combat.fire", "params": {"power": 1}})
        res1 = proc.tick(16)
        self.assertTrue(res1.acks[0]["ok"])
        self.assertEqual(len(res1.applied_acts), 1)

        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "act", "id": "r_num", "action": "combat.fire", "params": {"power": 1.0}})
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])
        self.assertEqual(len(res2.applied_acts), 0)

    def test_probe_10_terminal_goal_evicted_after_dedup_window(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g_reuse", "action": "locomotion.move_to"})
        proc.tick(16)
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.cancel", "id": "r2", "goal_id": "g_reuse"})
        proc.tick(16)

        # Within window -> id_conflict
        clk.advance(1_000)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r3", "goal_id": "g_reuse", "action": "locomotion.move_to"})
        res_conflict = proc.tick(16)
        self.assertFalse(res_conflict.acks[0]["ok"])
        self.assertEqual(res_conflict.acks[0]["code"], "id_conflict")

        # Past 60s dedup window -> evicted, can reuse goal_id with new req_id
        clk.advance(61_000)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r4", "goal_id": "g_reuse", "action": "locomotion.move_to"})
        res_ok = proc.tick(16)
        self.assertTrue(res_ok.acks[0]["ok"])
        self.assertEqual(res_ok.acks[0]["goal_status"], "running")

    def test_probe_11_state_change_clears_owner_acquired_by_act(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "act", "id": "h_fire", "action": "combat.fire"})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "fire"), "human")

        proc.set_game_state("pause")
        clk.advance(16)
        proc.tick(16)
        self.assertIsNone(proc.get_channel_owner("p1", "fire"))

    def test_probe_12_same_actor_goal_replace_preserves_longer_hold(self) -> None:
        defs = _default_action_defs()
        defs["locomotion.long_goal"] = ActionDef(name="locomotion.long_goal", kind="goal", channel="move", hold_ms=1000)
        clk = FakeClock(1_000)
        proc = InProcessor(action_defs=defs, clock_ms=clk)
        proc.register_connection("conn_human", 1, [ActorRegistration(actor="human", target="p1", priority=100)])
        proc.register_connection("conn_ai", 1, [ActorRegistration(actor="ai", target="p1", priority=50)])

        proc.enqueue("conn_human", {"type": "goal.start", "id": "h1", "goal_id": "g1", "action": "locomotion.long_goal"})
        proc.tick(16)  # hold_until = 2000

        clk.advance(100)  # now = 1100
        # Replace own goal with shorter hold_ms=300 -> hold_until must remain 2000 (not shrink to 1400)
        proc.enqueue("conn_human", {"type": "goal.start", "id": "h2", "goal_id": "g2", "action": "locomotion.move_to"})
        proc.tick(16)
        ch = proc._channels[("p1", "move")]
        self.assertEqual(ch.hold_until_ms, 2_000)

    def test_probe_13_custom_state_policy_pause_and_cancel(self) -> None:
        clk = FakeClock(1_000)
        proc = InProcessor(
            action_defs=_default_action_defs(),
            clock_ms=clk,
            state_policies={"dialogue": "pause", "loading": "cancel"},
        )
        proc.register_connection("conn_ai", 1, [ActorRegistration(actor="ai", target="p1", priority=50)])
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "g_start", "goal_id": "g1", "action": "combat.charge_bow"})
        proc.tick(100)

        # Custom pause state freezes sim_time and keeps goal running
        proc.set_game_state("dialogue")
        clk.advance(1_000)
        proc.tick(1_000)
        g = proc.get_goal("ai", "g1")
        assert g is not None
        self.assertEqual(g.status, "running")
        self.assertEqual(g.elapsed_sim_ms, 0)

        # Custom cancel state cancels goal with state_changed
        proc.set_game_state("loading")
        clk.advance(16)
        res = proc.tick(16)
        self.assertTrue(any(e["goal_id"] == "g1" and e["reason"] == "state_changed" for e in res.goal_events))
        self.assertEqual(proc.get_goal("ai", "g1").status, "cancelled")

    def test_probe_14_additive_delta_tick_limit_net_clamp_allows_reversal(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [5.0, 0.0]})
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [-5.0, 0.0]})
        res = proc.tick(16)
        deltas = res.applied_deltas.get(("p1", "aim"), [])
        self.assertEqual(deltas, [[5.0, 0.0], [-5.0, 0.0]])
        self.assertEqual(sum(d[0] for d in deltas), 0.0)


if __name__ == "__main__":
    unittest.main()
