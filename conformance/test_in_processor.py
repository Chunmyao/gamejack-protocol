"""Tick-level conformance & edge-case tests for GameJack In protocol v1.2 (InProcessor).

Written test-first with an injectable fake clock (zero network, zero sleep).
"""

from __future__ import annotations

import math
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
            channels=["move"],
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=300,
        ),
        "locomotion.move_to": ActionDef(
            name="locomotion.move_to",
            kind="goal",
            channels=["move"],
            hold_ms=300,
            supports_commit=False,
        ),
        "vehicle.throttle": ActionDef(
            name="vehicle.throttle",
            kind="signal",
            channels=["throttle"],
            mode="absolute",
            default_value=0.0,
            value_type="number",
            hold_ms=300,
        ),
        "vehicle.cruise_throttle": ActionDef(
            name="vehicle.cruise_throttle",
            kind="signal",
            channels=["throttle"],
            mode="absolute",
            on_timeout="keep_last",
            default_value=0.0,
            value_type="number",
            hold_ms=300,
        ),
        "camera.look_delta": ActionDef(
            name="camera.look_delta",
            kind="signal",
            channels=["aim"],
            mode="delta",
            mix="exclusive",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=300,
        ),
        "camera.assist_delta": ActionDef(
            name="camera.assist_delta",
            kind="signal",
            channels=["aim"],
            mode="delta",
            mix="additive",
            delta_tick_limit=[5.0, 5.0],
            default_value=[0.0, 0.0],
            value_type="vec2",
        ),
        "combat.fire": ActionDef(
            name="combat.fire",
            kind="act",
            channels=["fire"],
            hold_ms=300,
        ),
        "combat.ping": ActionDef(
            name="combat.ping",
            kind="act",
            channels=["move"],
            interrupts_goal=False,
            hold_ms=300,
        ),
        "combat.attack": ActionDef(
            name="combat.attack",
            kind="act",
            channels=["combat"],
            max_seq_lag=2,
            require_seq=False,
            hold_ms=300,
        ),
        "combat.charge_bow": ActionDef(
            name="combat.charge_bow",
            kind="goal",
            channels=["combat"],
            supports_commit=True,
            max_duration_ms=500,
            hold_ms=300,
        ),
        "unit.move_to": ActionDef(
            name="unit.move_to",
            kind="goal",
            channels=["unit_move"],
            scope_param="unit_id",
            scopes_param="unit_ids",
            supports_commit=False,
            hold_ms=300,
        ),
        "ui.confirm": ActionDef(
            name="ui.confirm",
            kind="act",
            channels=["ui"],
            available_in=["gameplay", "menu", "pause"],
            hold_ms=0,
        ),
        "xr.right_hand_pose": ActionDef(
            name="xr.right_hand_pose",
            kind="signal",
            channels=["right_hand"],
            mode="absolute",
            on_timeout="keep_last",
            default_value=[0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
            value_type="pose7",
            hold_ms=300,
        ),
        "locomotion.steer_cancel": ActionDef(
            name="locomotion.steer_cancel",
            kind="signal",
            channels=["move"],
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            on_own_signal="cancel",
            hold_ms=300,
        ),
        "combat.long_hold_move": ActionDef(
            name="combat.long_hold_move",
            kind="signal",
            channels=["move"],
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=1000,
        ),
        "combat.short_hold_move": ActionDef(
            name="combat.short_hold_move",
            kind="signal",
            channels=["move"],
            mode="rate",
            default_value=[0.0, 0.0],
            value_type="vec2",
            hold_ms=200,
        ),
        "combat.zero_hold_interrupt": ActionDef(
            name="combat.zero_hold_interrupt",
            kind="act",
            channels=["move"],
            interrupts_goal=True,
            hold_ms=0,
        ),
    }


def _make_processor(clock: FakeClock | None = None) -> tuple[InProcessor, FakeClock]:
    clk = clock or FakeClock()
    proc = InProcessor(action_defs=_default_action_defs(), clock_ms=clk)
    proc.register_connection(
        "conn_human",
        1,
        [ActorRegistration(actor="human", target="p1", priority=100, allowed_scopes={"u1", "u2", "u3"})],
    )
    proc.register_connection(
        "conn_ai",
        1,
        [ActorRegistration(actor="ai", target="p1", priority=50, allowed_scopes={"u1", "u2", "u3"})],
    )
    return proc, clk


class TestInProcessorCore13(unittest.TestCase):
    """The 13 core conformance scenarios."""

    def test_01_human_joystick_overrides_ai_move_to_goal_same_channel(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to", "params": {"x": 10}},
        )
        res1 = proc.tick(16)
        self.assertTrue(res1.acks[0]["ok"])
        self.assertEqual(proc.get_channel_owner("p1", "move"), "ai")

        clk.advance(16)
        proc.enqueue(
            "conn_human",
            {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 200},
        )
        res2 = proc.tick(16)

        self.assertTrue(
            any(
                e["goal_id"] == "g1" and e["status"] == "interrupted" and e["reason"] == "slot_override"
                for e in res2.goal_events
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
            (
                "conn_ai",
                {"type": "goal.start", "id": "ai_g1", "goal_id": "g_ai", "action": "locomotion.move_to", "params": {"x": 5}},
            ),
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
            snapshot = {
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
                baseline = snapshot
            else:
                self.assertEqual(snapshot, baseline)

        assert baseline is not None
        self.assertEqual(baseline["move_val"], [-1.0, 0.0])
        self.assertEqual(baseline["move_owner"], "human")
        self.assertEqual(baseline["aim_deltas_sum"], [11.0, -1.5])

    def test_03_same_actor_two_deltas_in_one_tick_applied_once_each(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "camera.look_delta", "value": [3.0, -1.0]})
        proc.enqueue("conn_human", {"type": "signal", "action": "camera.look_delta", "value": [2.0, 4.0]})
        res = proc.tick(16)

        deltas = res.applied_deltas.get(("p1", "aim"), [])
        self.assertEqual(deltas, [[3.0, -1.0], [2.0, 4.0]])
        self.assertEqual(
            [sum(d[0] for d in deltas), sum(d[1] for d in deltas)],
            [5.0, 3.0],
        )

    def test_04_additive_assist_delta_works_when_aim_unowned_without_taking_owner(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [0.0, -2.5]})
        res = proc.tick(16)

        self.assertEqual(res.applied_deltas.get(("p1", "aim"), []), [[0.0, -2.5]])
        self.assertIsNone(proc.get_channel_owner("p1", "aim"))

    def test_05_absolute_zero_from_human_overrides_ai_0_8_then_reverts_after_hold(self) -> None:
        proc, clk = _make_processor()
        # Tick 1: AI sets throttle 0.8
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.8, "ttl_ms": 1000})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.8)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "ai")

        # Tick 2: Human sends explicit 0.0 (absolute -> active on receive)
        clk.advance(16)
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.0, "ttl_ms": 100})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "human")
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)

        # Tick 3: Human stops sending; ttl (100ms) expired at +150ms, still inside hold_ms (300ms)
        clk.advance(150)
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.8, "ttl_ms": 1000})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "human")
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)

        # Tick 4: Past hold_ms (+200ms -> total 350ms > 300ms) -> human releases, AI reclaims 0.8
        clk.advance(200)
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "ai")
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.8)

    def test_06_keep_last_resets_to_default_on_disconnect_without_affecting_other_actors(self) -> None:
        proc, clk = _make_processor()
        proc.register_connection(
            "conn_p2",
            1,
            [ActorRegistration(actor="p2_human", target="p2", priority=100)],
        )
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.cruise_throttle", "value": 0.8, "ttl_ms": 100})
        proc.enqueue("conn_p2", {"type": "signal", "action": "vehicle.cruise_throttle", "value": 0.6, "ttl_ms": 500})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.8)
        self.assertEqual(proc.get_effective_signal("p2", "vehicle.cruise_throttle"), 0.6)

        # Expire p1 ttl -> keep_last retains 0.8
        clk.advance(150)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.8)

        # Disconnect p1 human -> resets to default 0.0 ignoring keep_last; p2 unaffected
        proc.disconnect("conn_human", 1)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.0)
        self.assertEqual(proc.get_effective_signal("p2", "vehicle.cruise_throttle"), 0.6)

    def test_07_pause_rejects_gameplay_inputs_preserves_goal_and_freezes_max_duration(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "r1", "goal_id": "g_bow", "action": "combat.charge_bow"},
        )
        proc.tick(200)  # sim elapsed 200 / 500ms
        self.assertEqual(proc.get_goal("ai", "g_bow").status, "running")  # type: ignore[union-attr]

        # Enter pause
        proc.set_game_state("pause")
        clk.advance(100)
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 500})
        proc.enqueue("conn_ai", {"type": "act", "id": "r_fire", "action": "combat.fire"})
        res_pause = proc.tick(10_000)  # huge dt during pause -> must NOT expire 500ms max_duration

        self.assertEqual(res_pause.acks[0]["code"], "not_controllable")
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])
        self.assertEqual(proc.get_goal("ai", "g_bow").status, "running")  # type: ignore[union-attr]

        # Resume gameplay -> no residual movement, goal still running
        proc.set_game_state("gameplay")
        clk.advance(16)
        proc.tick(100)  # sim elapsed 300 / 500ms
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])
        self.assertEqual(proc.get_goal("ai", "g_bow").status, "running")  # type: ignore[union-attr]

    def test_08_resend_executed_act_after_seq_expires_returns_cached_result_not_seq_stale(self) -> None:
        proc, clk = _make_processor()
        # Tick 1: current_seq = 1
        proc.enqueue(
            "conn_ai",
            {"type": "act", "id": "r_atk", "action": "combat.attack", "state_seq": 1},
        )
        res1 = proc.tick(16)
        self.assertTrue(res1.acks[0]["ok"])

        # Advance 5 ticks so state_seq=1 would be stale (max_seq_lag=2)
        for _ in range(5):
            clk.advance(16)
            proc.tick(16)

        proc.enqueue(
            "conn_ai",
            {"type": "act", "id": "r_atk", "action": "combat.attack", "state_seq": 1},
        )
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])
        self.assertEqual(len(res2.applied_acts), 0)  # not executed a second time

    def test_09_batch_suppressed_aim_stops_fire_without_warning(self) -> None:
        proc, clk = _make_processor()
        # Human claims aim channel
        proc.enqueue("conn_human", {"type": "signal", "action": "camera.look_delta", "value": [5.0, 0.0]})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "aim"), "human")

        # AI sends batch [look_delta, fire] during human hold_ms
        clk.advance(50)
        proc.enqueue(
            "conn_ai",
            {
                "type": "batch",
                "id": "b1",
                "items": [
                    {"type": "signal", "action": "camera.look_delta", "value": [15.0, 0.0]},
                    {"type": "act", "id": "r_fire", "action": "combat.fire"},
                ],
            },
        )
        res = proc.tick(16)
        self.assertEqual(len(res.applied_acts), 0)
        self.assertEqual(len(res.warnings), 0)
        batch_ack = next(a for a in res.acks if a["id"] == "b1")
        self.assertFalse(batch_ack["ok"])
        self.assertEqual(batch_ack["failed_index"], 0)
        self.assertEqual(batch_ack["code"], "slot_busy")

        # Unexecuted tail item r_fire must NOT occupy idempotency cache
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "act", "id": "r_fire", "action": "combat.fire"})
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])
        self.assertEqual(len(res2.applied_acts), 1)

    def test_10_batch_cancel_noop_continues_to_start_new_goal(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue(
            "conn_ai",
            {
                "type": "batch",
                "id": "b_swap",
                "items": [
                    {"type": "goal.cancel", "id": "r_c", "goal_id": "g_already_done"},
                    {
                        "type": "goal.start",
                        "id": "r_s",
                        "goal_id": "g_new",
                        "action": "locomotion.move_to",
                        "params": {"x": 3},
                    },
                ],
            },
        )
        res = proc.tick(16)
        batch_ack = next(a for a in res.acks if a["id"] == "b_swap")
        self.assertTrue(batch_ack["ok"])
        self.assertEqual(proc.get_goal("ai", "g_new").status, "running")  # type: ignore[union-attr]

    def test_11_rejected_goal_start_does_not_occupy_goal_id_on_retry(self) -> None:
        proc, clk = _make_processor()
        # Human occupies move channel
        proc.enqueue("conn_human", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 100})
        proc.tick(16)

        # AI goal.start rejected with slot_busy
        clk.advance(16)
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to", "params": {"x": 9}},
        )
        res1 = proc.tick(16)
        self.assertFalse(res1.acks[0]["ok"])
        self.assertEqual(res1.acks[0]["code"], "slot_busy")

        # After human ttl + hold_ms expires, AI retries same goal_id with new id
        clk.advance(450)
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "r2", "goal_id": "g1", "action": "locomotion.move_to", "params": {"x": 9}},
        )
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])
        self.assertEqual(proc.get_goal("ai", "g1").status, "running")  # type: ignore[union-attr]

    def test_12_multi_unit_goal_is_atomic_when_one_unit_is_busy(self) -> None:
        proc, clk = _make_processor()
        # Human occupies u2
        proc.enqueue(
            "conn_human",
            {"type": "goal.start", "id": "h1", "goal_id": "gh2", "action": "unit.move_to", "params": {"unit_id": "u2"}},
        )
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "unit_move", "u2"), "human")

        # AI requests [u1, u2, u3] -> must reject atomically, u1 and u3 untouched
        clk.advance(16)
        proc.enqueue(
            "conn_ai",
            {
                "type": "goal.start",
                "id": "a1",
                "goal_id": "ga_all",
                "action": "unit.move_to",
                "params": {"unit_ids": ["u1", "u2", "u3"]},
            },
        )
        res = proc.tick(16)
        self.assertFalse(res.acks[0]["ok"])
        self.assertEqual(res.acks[0]["code"], "slot_busy")
        self.assertIsNone(proc.get_channel_owner("p1", "unit_move", "u1"))
        self.assertEqual(proc.get_channel_owner("p1", "unit_move", "u2"), "human")
        self.assertIsNone(proc.get_channel_owner("p1", "unit_move", "u3"))

    def test_13_high_priority_non_interrupting_act_preserves_ai_goal_and_owner(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "a1", "goal_id": "g_move", "action": "locomotion.move_to", "params": {"x": 5}},
        )
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "move"), "ai")

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "h_ping", "action": "combat.ping"})
        res = proc.tick(16)
        self.assertTrue(res.acks[0]["ok"])
        self.assertEqual(len(res.applied_acts), 1)
        self.assertEqual(proc.get_goal("ai", "g_move").status, "running")  # type: ignore[union-attr]
        self.assertEqual(proc.get_channel_owner("p1", "move"), "ai")


class TestInProcessorEdgeCases(unittest.TestCase):
    """Additional v1.2 boundary & regression tests."""

    def test_14_batch_aim_before_fire_sees_delta_immediately(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue(
            "conn_human",
            {
                "type": "batch",
                "id": "b_aim_fire",
                "items": [
                    {"type": "signal", "action": "camera.look_delta", "value": [12.0, -3.0]},
                    {"type": "act", "id": "r_f", "action": "combat.fire"},
                ],
            },
        )
        res = proc.tick(16)
        self.assertEqual(len(res.applied_acts), 1)
        # Fire snapshot must already reflect the consumed look_delta
        self.assertEqual(res.applied_acts[0]["aim_delta_before_act"], [[12.0, -3.0]])

    def test_15_id_conflict_and_unauthorized_not_cached(self) -> None:
        proc, clk = _make_processor()
        # AI tries to spoof human with id="r_spoof" -> unauthorized, MUST NOT pollute human's cache
        proc.enqueue("conn_ai", {"type": "act", "actor": "human", "id": "r_spoof", "action": "combat.fire"})
        res1 = proc.tick(16)
        self.assertEqual(res1.acks[0]["code"], "actor_unauthorized")

        # Legitimate human uses same id="r_spoof" -> succeeds
        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "r_spoof", "action": "combat.fire"})
        res2 = proc.tick(16)
        self.assertTrue(res2.acks[0]["ok"])

        # Same id with different params/action -> id_conflict and original cache preserved
        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "r_spoof", "action": "combat.ping"})
        res3 = proc.tick(16)
        self.assertEqual(res3.acks[0]["code"], "id_conflict")

    def test_16_stale_disconnect_generation_does_not_clear_reconnected_session(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.9, "ttl_ms": 500})
        proc.tick(16)

        # Reconnect with generation 2
        proc.register_connection(
            "conn_human",
            2,
            [ActorRegistration(actor="human", target="p1", priority=100)],
        )
        # Stale disconnect from generation 1 arrives late -> must be ignored
        proc.disconnect("conn_human", 1)
        clk.advance(16)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.9)

    def test_17_ttl_zero_revokes_and_keeps_hold_window_and_allowed_in_pause(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.7, "ttl_ms": 500})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "human")

        # Explicit revoke with ttl_ms=0 in gameplay -> resets to 0, does not write 0.99, hold_ms still active
        clk.advance(20)
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.99, "ttl_ms": 0})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "human")

        # Explicit revoke with ttl_ms=0 while paused -> allowed (no not_controllable error)
        proc.set_game_state("pause")
        clk.advance(20)
        proc.enqueue(
            "conn_human",
            {
                "type": "batch",
                "id": "b_rev_pause",
                "items": [{"type": "signal", "action": "vehicle.throttle", "value": 0.0, "ttl_ms": 0}],
            },
        )
        res = proc.tick(16)
        self.assertTrue(res.acks[0]["ok"])

    def test_18_goal_commit_merges_params_and_unsupported_returns_error(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue(
            "conn_ai",
            {
                "type": "goal.start",
                "id": "r1",
                "goal_id": "g_bow",
                "action": "combat.charge_bow",
                "params": {"dir": [1.0, 0.0]},
            },
        )
        proc.tick(16)

        clk.advance(16)
        proc.enqueue(
            "conn_ai",
            {"type": "goal.commit", "id": "r2", "goal_id": "g_bow", "params": {"release_speed": 1.0}},
        )
        res = proc.tick(16)
        self.assertTrue(res.acks[0]["ok"])
        goal = proc.get_goal("ai", "g_bow")
        assert goal is not None
        self.assertEqual(goal.status, "succeeded")
        self.assertEqual(goal.params, {"dir": [1.0, 0.0], "release_speed": 1.0})

        # Unsupported commit on move_to
        clk.advance(16)
        proc.enqueue(
            "conn_ai",
            {"type": "goal.start", "id": "r3", "goal_id": "g_mv", "action": "locomotion.move_to", "params": {"x": 1}},
        )
        proc.tick(16)
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.commit", "id": "r4", "goal_id": "g_mv"})
        res2 = proc.tick(16)
        self.assertEqual(res2.acks[0]["code"], "unsupported")

    def test_19_goal_max_duration_timeout_is_failed_with_timeout_reason(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g_bow", "action": "combat.charge_bow"})
        proc.tick(16)  # goal starts during this tick
        clk.advance(300)
        proc.tick(300)  # elapsed 300ms
        clk.advance(250)
        res = proc.tick(250)  # elapsed 550ms > 500ms
        self.assertTrue(
            any(
                e["goal_id"] == "g_bow" and e["status"] == "failed" and e["reason"] == "timeout"
                for e in res.goal_events
            )
        )

    def test_20_unrecoverable_state_change_cancels_goal_resets_keep_last_and_keeps_seq(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.cruise_throttle", "value": 0.9, "ttl_ms": 500})
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)
        seq_before = proc.current_seq

        proc.set_game_state("cutscene")
        clk.advance(16)
        res = proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.0)
        self.assertTrue(
            any(
                e["goal_id"] == "g1" and e["status"] == "cancelled" and e["reason"] == "state_changed"
                for e in res.goal_events
            )
        )
        self.assertGreater(proc.current_seq, seq_before)

    def test_21_pose7_quaternion_normalization_and_zero_quat_warning(self) -> None:
        proc, clk = _make_processor()
        # Non-unit quaternion -> normalized
        proc.enqueue(
            "conn_human",
            {
                "type": "signal",
                "action": "xr.right_hand_pose",
                "value": [1.0, 2.0, 3.0, 0.0, 0.71, 0.0, 0.71],
                "ttl_ms": 200,
            },
        )
        res1 = proc.tick(16)
        self.assertEqual(len(res1.warnings), 0)
        pose = proc.get_effective_signal("p1", "xr.right_hand_pose")
        norm = math.sqrt(sum(c * c for c in pose[3:7]))
        self.assertAlmostEqual(norm, 1.0, places=5)

        # Zero quaternion -> discarded + warning
        clk.advance(16)
        proc.enqueue(
            "conn_human",
            {
                "type": "signal",
                "action": "xr.right_hand_pose",
                "value": [1.0, 2.0, 3.0, 0.0, 0.0, 0.0, 0.0],
                "ttl_ms": 200,
            },
        )
        res2 = proc.tick(16)
        self.assertEqual(len(res2.warnings), 1)

    def test_22_additive_tick_limit_clamps_cumulative_deltas_and_blocked_by_higher_goal(self) -> None:
        proc, clk = _make_processor()
        # Two additive deltas exceeding [5.0, 5.0] limit
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [3.0, 0.0]})
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [4.0, 0.0]})
        res = proc.tick(16)
        total_x = sum(d[0] for d in res.applied_deltas.get(("p1", "aim"), []))
        self.assertAlmostEqual(total_x, 5.0, places=5)

        # Delta with ttl_ms -> invalid_params warning
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "camera.assist_delta", "value": [1.0, 0.0], "ttl_ms": 100})
        res2 = proc.tick(16)
        self.assertEqual(len(res2.warnings), 1)
        self.assertEqual(res2.warnings[0]["code"], "invalid_params")

    def test_23_on_own_signal_ignore_and_cancel(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)

        # Default on_own_signal = ignore
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 200})
        proc.tick(16)
        self.assertEqual(proc.get_goal("ai", "g1").status, "running")  # type: ignore[union-attr]
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])

        # on_own_signal = cancel (active signal cancels own goal)
        clk.advance(16)
        proc.enqueue(
            "conn_ai",
            {"type": "signal", "action": "locomotion.steer_cancel", "value": [0.5, 0.0], "ttl_ms": 200},
        )
        res = proc.tick(16)
        self.assertTrue(any(e["goal_id"] == "g1" and e["status"] == "cancelled" for e in res.goal_events))
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.steer_cancel"), [0.5, 0.0])

    def test_24_multi_actor_connection_requires_explicit_actor_and_scope_auth(self) -> None:
        proc, _ = _make_processor()
        proc.register_connection(
            "conn_mux",
            1,
            [
                ActorRegistration(actor="mux_1", target="p1", priority=60, allowed_scopes={"u1"}),
                ActorRegistration(actor="mux_2", target="p1", priority=60, allowed_scopes={"u2"}),
            ],
        )
        # Missing actor on multi-actor connection -> malformed
        proc.enqueue("conn_mux", {"type": "act", "id": "m1", "action": "combat.fire"})
        # Unauthorized scope u2 by mux_1 -> actor_unauthorized
        proc.enqueue(
            "conn_mux",
            {
                "type": "goal.start",
                "actor": "mux_1",
                "id": "m2",
                "goal_id": "gm2",
                "action": "unit.move_to",
                "params": {"unit_id": "u2"},
            },
        )
        res = proc.tick(16)
        codes = {a["id"]: a["code"] for a in res.acks}
        self.assertEqual(codes["m1"], "malformed")
        self.assertEqual(codes["m2"], "actor_unauthorized")


class TestInProcessorV13Probes(unittest.TestCase):
    """The 5 regression probes + same-priority shuffle + v1.3 edge cases."""

    def test_probe_1_suppressed_absolute_zero_stored_so_ai_stops_after_human_releases(self) -> None:
        proc, clk = _make_processor()
        # AI sets throttle 0.8
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.8, "ttl_ms": 2000})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.8)

        # Human takes over with 0.5
        clk.advance(16)
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.throttle", "value": 0.5, "ttl_ms": 100})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "throttle"), "human")

        # While suppressed by human, AI sends 0.0 (stop)
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "signal", "action": "vehicle.throttle", "value": 0.0, "ttl_ms": 2000})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.5)

        # Human ttl + hold_ms expire -> AI's 0.0 must take effect (NOT old 0.8!)
        clk.advance(450)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.throttle"), 0.0)

    def test_probe_2_existing_signal_suppressed_when_owner_starts_goal_on_same_channel(self) -> None:
        proc, clk = _make_processor()
        # AI sends move signal with 5s ttl
        proc.enqueue("conn_ai", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 5000})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [1.0, 0.0])

        # AI starts move_to goal on same channel -> signal must NOT drive character alongside goal
        clk.advance(16)
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)
        self.assertEqual(proc.get_goal("ai", "g1").status, "running")  # type: ignore[union-attr]
        self.assertEqual(proc.get_effective_signal("p1", "locomotion.move"), [0.0, 0.0])

    def test_probe_3_keep_last_value_remains_readable_after_owner_releases(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.cruise_throttle", "value": 0.75, "ttl_ms": 100})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.75)

        # Advance 1000ms (past ttl 100ms AND hold_ms 300ms) -> owner released, but keep_last value still readable
        clk.advance(1000)
        proc.tick(16)
        self.assertIsNone(proc.get_channel_owner("p1", "throttle"))
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.75)

    def test_probe_4_disconnect_while_in_keep_last_clears_stored_value_permanently(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_human", {"type": "signal", "action": "vehicle.cruise_throttle", "value": 0.8, "ttl_ms": 100})
        proc.tick(16)

        # Enter keep_last state (expired, past hold_ms)
        clk.advance(500)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.8)

        # Disconnect while in keep_last state
        proc.disconnect("conn_human", 1)
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.0)

        # Reconnect and only send an unrelated act -> old 0.8 must NOT resurrect
        proc.register_connection(
            "conn_human",
            2,
            [ActorRegistration(actor="human", target="p1", priority=100)],
        )
        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "r_brake", "action": "combat.fire"})
        proc.tick(16)
        self.assertEqual(proc.get_effective_signal("p1", "vehicle.cruise_throttle"), 0.0)

    def test_probe_5_new_owner_does_not_inherit_previous_owner_longer_hold_ms(self) -> None:
        proc, clk = _make_processor()
        # AI takes move channel with 1000ms hold_ms
        proc.enqueue("conn_ai", {"type": "signal", "action": "combat.long_hold_move", "value": [0.0, 1.0], "ttl_ms": 100})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "move"), "ai")

        # Human takes over with 200ms hold_ms
        clk.advance(16)
        proc.enqueue("conn_human", {"type": "signal", "action": "combat.short_hold_move", "value": [1.0, 0.0], "ttl_ms": 50})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "move"), "human")

        # Advance 250ms (> human 200ms hold_ms, < AI's old 1000ms hold_ms) -> human must release!
        clk.advance(250)
        proc.tick(16)
        self.assertIsNone(proc.get_channel_owner("p1", "move"))

    def test_probe_6_same_priority_actors_shuffled_200_rounds_zero_divergence(self) -> None:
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
            clk = FakeClock(2000)
            proc = InProcessor(action_defs=_default_action_defs(), clock_ms=clk)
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

    def test_probe_7_zero_hold_act_interrupting_goal_releases_owner(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_ai", {"type": "goal.start", "id": "a1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick(16)
        self.assertEqual(proc.get_channel_owner("p1", "move"), "ai")

        clk.advance(16)
        proc.enqueue("conn_human", {"type": "act", "id": "h1", "action": "combat.zero_hold_interrupt"})
        res = proc.tick(16)
        self.assertTrue(res.acks[0]["ok"])
        self.assertTrue(any(e["goal_id"] == "g1" and e["status"] == "interrupted" for e in res.goal_events))
        # Old owner must NOT stay owner after being interrupted by a hold_ms=0 act
        self.assertIsNone(proc.get_channel_owner("p1", "move"))


if __name__ == "__main__":
    unittest.main()
