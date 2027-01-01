"""Tick-level conformance tests for GameJack In protocol (v1.5 minimal Core).

Injectable fake wall clock, zero network, zero sleep (except 15ms check on default monotonic clock).
Covers all v1.5 Core guarantees plus explicit regressions for the 7 Core kernel bugs.
"""

from __future__ import annotations

import math
import sys
import time
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SDK_SRC = _REPO_ROOT / "sdk" / "python" / "src"
if str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

from gamejack.in_processor import (  # noqa: E402
    ActionDef,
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
            mode="state",
            default_value=[0.0, 0.0],
            value_type="vec2",
        ),
        "camera.look_delta": ActionDef(
            name="camera.look_delta",
            kind="signal",
            mode="delta",
            default_value=[0.0, 0.0],
            value_type="vec2",
        ),
        "combat.charge_bow": ActionDef(
            name="combat.charge_bow",
            kind="signal",
            mode="state",
            default_value=False,
            value_type="bool",
        ),
        "sensor.untyped": ActionDef(
            name="sensor.untyped",
            kind="signal",
            mode="state",
            default_value=0.0,
        ),
        "locomotion.move_to": ActionDef(name="locomotion.move_to", kind="goal"),
        "turn.move_to": ActionDef(name="turn.move_to", kind="goal", strict_seq=True),
        "combat.fire": ActionDef(name="combat.fire", kind="act"),
        "turn.move": ActionDef(name="turn.move", kind="act", strict_seq=True),
        "ui.confirm": ActionDef(name="ui.confirm", kind="act"),
    }


def _make_processor(
    clock: FakeClock | None = None,
    *,
    dedup_ttl_ms: int = 60_000,
    dedup_max_entries: int = 1000,
    expose_all: bool = True,
) -> tuple[InProcessor, FakeClock]:
    clk = clock or FakeClock()
    defs = _default_action_defs()
    proc = InProcessor(
        action_defs=defs,
        clock_ms=clk,
        dedup_ttl_ms=dedup_ttl_ms,
        dedup_max_entries=dedup_max_entries,
    )
    proc.register_connection("conn_p1", 1, ["ai_1"])
    proc.register_connection("conn_p2", 1, ["human_2"])
    if expose_all:
        proc.set_exposed_actions("ai_1", defs.keys())
        proc.set_exposed_actions("human_2", defs.keys())
    return proc, clk


class TestInProcessorV15MinimalCore(unittest.TestCase):
    def test_01_three_primitives_actor_isolation_and_delta_preservation(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_p1", {"type": "act", "id": "a1", "action": "combat.fire", "params": {"unit_id": "u1"}})
        # Same-tick state overwrites; same-tick deltas are all preserved in arrival order
        proc.enqueue("conn_p1", {"type": "signal", "action": "locomotion.move", "value": [0.0, 1.0], "ttl_ms": 200})
        proc.enqueue("conn_p1", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 200})
        proc.enqueue("conn_p1", {"type": "signal", "action": "camera.look_delta", "value": [2.0, 0.0]})
        proc.enqueue("conn_p1", {"type": "signal", "action": "camera.look_delta", "value": [3.0, -1.5]})
        proc.enqueue("conn_p2", {"type": "goal.start", "id": "g1_req", "goal_id": "g1", "action": "locomotion.move_to"})
        res = proc.tick()

        self.assertEqual(len(res.applied_acts), 1)
        self.assertEqual(res.applied_acts[0], {"actor": "ai_1", "action": "combat.fire", "params": {"unit_id": "u1"}})
        self.assertEqual(proc.get_effective_signal("ai_1", "locomotion.move"), [1.0, 0.0])
        self.assertEqual(res.applied_deltas[("ai_1", "camera.look_delta")], [[2.0, 0.0], [3.0, -1.5]])
        self.assertEqual(proc.get_goal("human_2", "g1").status, "running")  # type: ignore[union-attr]
        self.assertEqual(proc.get_effective_signal("human_2", "locomotion.move"), [0.0, 0.0])

        clk.advance(16)
        proc.enqueue("conn_p2", {"type": "goal.cancel", "id": "g1_cancel", "goal_id": "g1"})
        res2 = proc.tick()
        self.assertTrue(res2.acks[0]["ok"])
        self.assertEqual(proc.get_goal("human_2", "g1").status, "cancelled")  # type: ignore[union-attr]

    def test_02_signal_lease_clamp_optional_value_revoke_and_validation(self) -> None:
        proc, clk = _make_processor()
        proc.enqueue("conn_p1", {"type": "signal", "action": "combat.charge_bow", "value": True, "ttl_ms": 99_999})
        proc.tick()
        self.assertTrue(proc.get_effective_signal("ai_1", "combat.charge_bow"))

        # Clamped to max_ttl_ms=5000
        clk.advance(4_000)
        proc.tick()
        self.assertTrue(proc.get_effective_signal("ai_1", "combat.charge_bow"))
        clk.advance(1_100)
        proc.tick()
        self.assertFalse(proc.get_effective_signal("ai_1", "combat.charge_bow"))

        # Explicit revoke (ttl_ms <= 0): value is optional (omitted or ignored -> resets to default)
        proc.enqueue("conn_p1", {"type": "signal", "action": "combat.charge_bow", "value": True, "ttl_ms": 500})
        proc.tick()
        proc.enqueue("conn_p1", {"type": "signal", "action": "combat.charge_bow", "ttl_ms": 0})
        res_rev = proc.tick()
        self.assertEqual(res_rev.warnings, [])
        self.assertFalse(proc.get_effective_signal("ai_1", "combat.charge_bow"))

        # Delta rejects ttl_ms; untyped signal still rejects NaN / non-primitive values; empty action is malformed
        proc.enqueue("conn_p1", {"type": "signal", "action": "camera.look_delta", "value": [1.0, 0.0], "ttl_ms": 100})
        proc.enqueue("conn_p1", {"type": "signal", "action": "sensor.untyped", "value": math.nan, "ttl_ms": 100})
        proc.enqueue("conn_p1", {"type": "signal", "action": "sensor.untyped", "value": "bad", "ttl_ms": 100})
        proc.enqueue("conn_p1", {"type": "signal", "action": "", "value": 1.0, "ttl_ms": 100})
        res_w = proc.tick()
        codes = [w["code"] for w in res_w.warnings]
        self.assertEqual(codes, ["invalid_params", "invalid_params", "invalid_params", "malformed"])

    def test_03_zero_exception_per_actor_exposed_controls_gating(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_p1", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 2000})
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "g1_req", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick()
        self.assertEqual(proc.get_effective_signal("ai_1", "locomotion.move"), [1.0, 0.0])

        # Enter menu for ai_1 only (human_2 unaffected): locomotion.move resets, running goal stays running
        proc.set_exposed_actions("ai_1", {"ui.confirm"})
        proc.enqueue("conn_p1", {"type": "act", "id": "r_ui", "action": "ui.confirm"})
        proc.enqueue("conn_p1", {"type": "act", "id": "r_fire", "action": "combat.fire"})
        proc.enqueue("conn_p2", {"type": "act", "id": "h_fire", "action": "combat.fire"})
        proc.enqueue("conn_p1", {"type": "signal", "action": "camera.look_delta", "value": [3.0, 0.0]})
        proc.enqueue("conn_p1", {"type": "signal", "action": "locomotion.move", "ttl_ms": 0})
        proc.enqueue("conn_p1", {"type": "goal.cancel", "id": "r_cancel", "goal_id": "g1"})
        res_menu = proc.tick()
        acks = {a["id"]: a for a in res_menu.acks}
        self.assertTrue(acks["r_ui"]["ok"])
        self.assertEqual(acks["r_fire"]["code"], "not_controllable")
        self.assertTrue(acks["h_fire"]["ok"])
        self.assertNotIn(("ai_1", "camera.look_delta"), res_menu.applied_deltas)
        self.assertEqual(proc.get_effective_signal("ai_1", "locomotion.move"), [0.0, 0.0])
        # Zero-exception gate: running goal.cancel is rejected while locomotion.move_to is not exposed
        self.assertEqual(acks["r_cancel"]["code"], "not_controllable")
        self.assertEqual(proc.get_goal("ai_1", "g1").status, "running")  # type: ignore[union-attr]

        # Re-expose controls: same r_cancel id was NOT cached when rejected, so retry succeeds
        proc.set_exposed_actions("ai_1", proc.action_defs.keys())
        proc.enqueue("conn_p1", {"type": "goal.cancel", "id": "r_cancel", "goal_id": "g1"})
        res_c = proc.tick()
        self.assertTrue(res_c.acks[0]["ok"])
        self.assertEqual(proc.get_goal("ai_1", "g1").status, "cancelled")  # type: ignore[union-attr]

    def test_04_world_settles_or_cancels_goal_with_custom_reason(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "r1", "goal_id": "g_nav", "action": "locomotion.move_to"})
        proc.tick()

        # Game logic decides joystick interrupted pathfinding and cancels the goal
        proc.complete_goal("ai_1", "g_nav", status="cancelled", reason="interrupted_by_move")
        res = proc.tick()
        self.assertTrue(
            any(
                e["goal_id"] == "g_nav" and e["status"] == "cancelled" and e["reason"] == "interrupted_by_move"
                for e in res.goal_events
            )
        )
        with self.assertRaises(ValueError):
            proc.complete_goal("ai_1", "g_x", status="failed", reason="BadCamelCase")

    def test_05_strict_seq_validates_observed_seq_before_advancing(self) -> None:
        """Regression for Bug #1: strict_seq checks current_seq BEFORE advancing tick seq."""
        proc, _ = _make_processor()
        # Client observes initial frame seq == 0 before tick 1 runs
        self.assertEqual(proc.current_seq, 0)
        proc.enqueue("conn_p1", {"type": "act", "id": "t_missing", "action": "turn.move"})
        proc.enqueue("conn_p1", {"type": "act", "id": "t_future", "action": "turn.move", "state_seq": 1})
        proc.enqueue("conn_p1", {"type": "act", "id": "t_neg", "action": "turn.move", "state_seq": -1})
        proc.enqueue("conn_p1", {"type": "act", "id": "t_ok", "action": "turn.move", "state_seq": 0})
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "tg_stale", "goal_id": "g_turn", "action": "turn.move_to"})
        proc.enqueue(
            "conn_p1",
            {"type": "goal.start", "id": "tg_ok", "goal_id": "g_turn", "action": "turn.move_to", "state_seq": 0},
        )
        res = proc.tick()
        self.assertEqual(res.seq, 1)
        self.assertEqual(proc.current_seq, 1)
        acks = {a["id"]: a for a in res.acks}
        self.assertEqual(acks["t_missing"]["code"], "seq_stale")
        self.assertEqual(acks["t_future"]["code"], "seq_stale")
        self.assertEqual(acks["t_neg"]["code"], "invalid_params")
        self.assertTrue(acks["t_ok"]["ok"])
        self.assertEqual(acks["tg_stale"]["code"], "seq_stale")
        self.assertTrue(acks["tg_ok"]["ok"])

        # Next turn: client observes res.seq == 1 and acts on state_seq == 1; goal.cancel never needs state_seq
        proc.enqueue("conn_p1", {"type": "act", "id": "t2_stale", "action": "turn.move", "state_seq": 0})
        proc.enqueue("conn_p1", {"type": "act", "id": "t2_ok", "action": "turn.move", "state_seq": 1})
        proc.enqueue("conn_p1", {"type": "goal.cancel", "id": "tgc", "goal_id": "g_turn"})
        res2 = proc.tick()
        self.assertEqual(res2.seq, 2)
        acks2 = {a["id"]: a for a in res2.acks}
        self.assertEqual(acks2["t2_stale"]["code"], "seq_stale")
        self.assertTrue(acks2["t2_ok"]["ok"])
        self.assertTrue(acks2["tgc"]["ok"])
        self.assertEqual(proc.get_goal("ai_1", "g_turn").status, "cancelled")  # type: ignore[union-attr]

    def test_06_pure_id_dedup_and_non_reusable_goal_id_in_window(self) -> None:
        proc, clk = _make_processor(dedup_ttl_ms=1_000)
        # Protocol-rejected request is NOT cached -> same id can retry once exposed
        proc.set_exposed_actions("ai_1", set())
        proc.enqueue("conn_p1", {"type": "act", "id": "r_retry", "action": "combat.fire"})
        res_rej = proc.tick()
        self.assertEqual(res_rej.acks[0]["code"], "not_controllable")

        proc.set_exposed_actions("ai_1", proc.action_defs.keys())
        proc.enqueue("conn_p1", {"type": "act", "id": "r_retry", "action": "combat.fire"})
        res_ok = proc.tick()
        self.assertTrue(res_ok.acks[0]["ok"])
        self.assertEqual(len(res_ok.applied_acts), 1)

        # Resending an accepted act returns cached ok without re-executing in game logic
        proc.enqueue("conn_p1", {"type": "act", "id": "r_retry", "action": "combat.fire"})
        res_dup_act = proc.tick()
        self.assertTrue(res_dup_act.acks[0]["ok"])
        self.assertEqual(res_dup_act.applied_acts, [])

        # Start g1 -> cancel g1 (rc1) -> reusing goal_id g1 within dedup window is rejected with id_conflict
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "gs1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.tick()
        proc.enqueue("conn_p1", {"type": "goal.cancel", "id": "rc1", "goal_id": "g1"})
        proc.tick()

        proc.enqueue("conn_p1", {"type": "goal.start", "id": "gs2", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.enqueue("conn_p1", {"type": "goal.cancel", "id": "rc1", "goal_id": "g1"})
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "gs1", "goal_id": "g1", "action": "locomotion.move_to"})
        res_dup = proc.tick()
        acks = {a["id"]: a for a in res_dup.acks}
        self.assertEqual(acks["gs2"]["code"], "id_conflict")
        self.assertEqual(acks["rc1"]["goal_status"], "cancelled")
        self.assertEqual(acks["gs1"]["goal_status"], "cancelled")

        # After dedup_ttl_ms elapses, goal_id g1 is evicted and may be used again
        clk.advance(1_100)
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "gs_fresh", "goal_id": "g1", "action": "locomotion.move_to"})
        res_fresh = proc.tick()
        self.assertTrue(res_fresh.acks[0]["ok"])
        self.assertEqual(res_fresh.acks[0]["goal_status"], "running")

    def test_07_disconnect_signal_reset_goal_preservation_and_per_actor_takeover(self) -> None:
        proc, _ = _make_processor()
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "r1", "goal_id": "g1", "action": "locomotion.move_to"})
        proc.enqueue("conn_p1", {"type": "signal", "action": "combat.charge_bow", "value": True, "ttl_ms": 2000})
        proc.tick()

        # Seamless takeover by new connection with strictly higher actor_gen (2 > 1)
        proc.register_connection("conn_p1_new", 2, ["ai_1"])
        proc.enqueue("conn_p1", {"type": "act", "id": "old_pkg", "action": "combat.fire"})
        res_tk = proc.tick()
        self.assertEqual(res_tk.acks[0]["code"], "actor_unauthorized")
        self.assertEqual(proc.get_goal("ai_1", "g1").status, "running")  # type: ignore[union-attr]
        self.assertTrue(proc.get_effective_signal("ai_1", "combat.charge_bow"))

        # Stale disconnect from old connection ignored (no signal reset, no disconnect notification)
        proc.disconnect("conn_p1", 1)
        res_stale_dc = proc.tick()
        self.assertEqual(res_stale_dc.disconnected_actors, [])
        self.assertTrue(proc.get_effective_signal("ai_1", "combat.charge_bow"))
        self.assertEqual(proc.get_goal("ai_1", "g1").status, "running")  # type: ignore[union-attr]

        # Real disconnect resets state signals and notifies game, while leaving running goals intact
        proc.disconnect("conn_p1_new", 2)
        res_dc = proc.tick()
        self.assertEqual(res_dc.disconnected_actors, ["ai_1"])
        self.assertFalse(proc.get_effective_signal("ai_1", "combat.charge_bow"))
        self.assertEqual(res_dc.goal_events, [])
        self.assertEqual(proc.get_goal("ai_1", "g1").status, "running")  # type: ignore[union-attr]

        # Multiplexed gateway: taking over gw_a (gen=2) does NOT kick gw_b (gen=1) on the same connection
        proc.register_connection("conn_gw", 1, ["gw_a", "gw_b"])
        proc.set_exposed_actions("gw_a", proc.action_defs.keys())
        proc.set_exposed_actions("gw_b", proc.action_defs.keys())
        proc.enqueue("conn_gw", {"type": "act", "id": "m1", "action": "combat.fire"})
        proc.enqueue("conn_gw", {"type": "act", "id": "m2", "actor": "gw_a", "action": "combat.fire"})
        res_gw = proc.tick()
        acks = {a["id"]: a for a in res_gw.acks}
        self.assertEqual(acks["m1"]["code"], "malformed")
        self.assertTrue(acks["m2"]["ok"])

        proc.register_connection("conn_gw_a_new", 2, ["gw_a"])
        proc.enqueue("conn_gw", {"type": "act", "id": "m_a_old", "actor": "gw_a", "action": "combat.fire"})
        proc.enqueue("conn_gw", {"type": "act", "id": "m_b_ok", "actor": "gw_b", "action": "combat.fire"})
        res_iso = proc.tick()
        acks_iso = {a["id"]: a for a in res_iso.acks}
        self.assertEqual(acks_iso["m_a_old"]["code"], "actor_unauthorized")
        self.assertTrue(acks_iso["m_b_ok"]["ok"])

    # ------------------------------------------------------------------
    # Explicit regressions for Core kernel bugs #2 ~ #7
    # ------------------------------------------------------------------

    def test_08_unified_fifo_inbox_preserves_causal_order(self) -> None:
        """Regression for Bug #2: act arriving BEFORE disconnect in same tick must execute, not fail."""
        proc, _ = _make_processor()
        proc.tick()  # flush initial register + expose

        proc.enqueue("conn_p1", {"type": "act", "id": "before_dc", "action": "combat.fire"})
        proc.disconnect("conn_p1", 1)
        proc.enqueue("conn_p1", {"type": "act", "id": "after_dc", "action": "combat.fire"})
        res = proc.tick()

        acks = {a["id"]: a for a in res.acks}
        self.assertTrue(acks["before_dc"]["ok"])
        self.assertEqual(len(res.applied_acts), 1)
        self.assertEqual(acks["after_dc"]["code"], "actor_unauthorized")
        self.assertEqual(res.disconnected_actors, ["ai_1"])

    def test_09_long_running_goal_start_idempotency_past_dedup_ttl(self) -> None:
        """Regression for Bug #3: resending original goal.start id past dedup_ttl_ms returns running, not id_conflict."""
        proc, clk = _make_processor(dedup_ttl_ms=1_000)
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "gs_long", "goal_id": "g_long", "action": "locomotion.move_to"})
        res1 = proc.tick()
        self.assertTrue(res1.acks[0]["ok"])

        # Advance well past dedup_ttl_ms while goal is still running
        clk.advance(120_000)
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "gs_long", "goal_id": "g_long", "action": "locomotion.move_to"})
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "gs_other", "goal_id": "g_long", "action": "locomotion.move_to"})
        res2 = proc.tick()
        acks = {a["id"]: a for a in res2.acks}
        self.assertTrue(acks["gs_long"]["ok"])
        self.assertEqual(acks["gs_long"]["goal_status"], "running")
        self.assertFalse(acks["gs_other"]["ok"])
        self.assertEqual(acks["gs_other"]["code"], "id_conflict")

    def test_10_noop_cancel_does_not_poison_dedup_cache(self) -> None:
        """Regression for Bug #4: noop cancel must not be cached and block a later cancel with same id."""
        proc, _ = _make_processor()
        proc.enqueue("conn_p1", {"type": "goal.cancel", "id": "c_early", "goal_id": "g_race"})
        res1 = proc.tick()
        self.assertTrue(res1.acks[0]["ok"])
        self.assertEqual(res1.acks[0]["code"], "noop")

        proc.enqueue("conn_p1", {"type": "goal.start", "id": "s_race", "goal_id": "g_race", "action": "locomotion.move_to"})
        proc.enqueue("conn_p1", {"type": "goal.cancel", "id": "c_early", "goal_id": "g_race"})
        res2 = proc.tick()
        acks = {a["id"]: a for a in res2.acks}
        self.assertTrue(acks["s_race"]["ok"])
        self.assertTrue(acks["c_early"]["ok"])
        self.assertEqual(acks["c_early"]["goal_status"], "cancelled")
        self.assertEqual(proc.get_goal("ai_1", "g_race").status, "cancelled")  # type: ignore[union-attr]

    def test_11_default_clock_is_real_monotonic_not_frozen_zero(self) -> None:
        """Regression for Bug #5: omitting clock_ms uses monotonic wall clock so leases actually expire."""
        defs = _default_action_defs()
        proc = InProcessor(action_defs=defs)
        proc.register_connection("conn_1", 1, ["ai_1"])
        proc.set_exposed_actions("ai_1", defs.keys())
        proc.enqueue("conn_1", {"type": "signal", "action": "combat.charge_bow", "value": True, "ttl_ms": 10})
        proc.tick()
        self.assertTrue(proc.get_effective_signal("ai_1", "combat.charge_bow"))

        time.sleep(0.025)
        proc.tick()
        self.assertFalse(proc.get_effective_signal("ai_1", "combat.charge_bow"))

    def test_12_exposed_controls_default_fail_closed(self) -> None:
        """Regression for Bug #6: newly registered actors have zero exposed controls until explicitly published."""
        proc, _ = _make_processor(expose_all=False)
        proc.enqueue("conn_p1", {"type": "act", "id": "a_blocked", "action": "combat.fire"})
        proc.enqueue("conn_p1", {"type": "goal.start", "id": "g_blocked", "goal_id": "g0", "action": "locomotion.move_to"})
        proc.enqueue("conn_p1", {"type": "signal", "action": "locomotion.move", "value": [1.0, 0.0], "ttl_ms": 500})
        proc.enqueue("conn_p1", {"type": "signal", "action": "camera.look_delta", "value": [5.0, 0.0]})
        res = proc.tick()

        acks = {a["id"]: a for a in res.acks}
        self.assertEqual(acks["a_blocked"]["code"], "not_controllable")
        self.assertEqual(acks["g_blocked"]["code"], "not_controllable")
        self.assertEqual(proc.get_effective_signal("ai_1", "locomotion.move"), [0.0, 0.0])
        self.assertEqual(res.applied_deltas, {})

    def test_13_cross_connection_actor_gen_blocks_lower_or_equal_hijack(self) -> None:
        """Regression for Bug #7: gen=1 or gen=5 from another connection cannot hijack an actor at gen=5."""
        proc, _ = _make_processor(expose_all=False)
        proc.register_connection("conn_hi", 5, ["ai_1"])
        proc.set_exposed_actions("ai_1", proc.action_defs.keys())
        proc.tick()

        # Stale / equal generation from different connections must be ignored
        proc.register_connection("conn_stale_1", 1, ["ai_1"])
        proc.register_connection("conn_stale_5", 5, ["ai_1"])
        proc.enqueue("conn_stale_1", {"type": "act", "id": "r_lo", "action": "combat.fire"})
        proc.enqueue("conn_stale_5", {"type": "act", "id": "r_eq", "action": "combat.fire"})
        proc.enqueue("conn_hi", {"type": "act", "id": "r_hi", "action": "combat.fire"})
        res = proc.tick()

        acks = {a["id"]: a for a in res.acks}
        self.assertEqual(acks["r_lo"]["code"], "actor_unauthorized")
        self.assertEqual(acks["r_eq"]["code"], "actor_unauthorized")
        self.assertTrue(acks["r_hi"]["ok"])

        # Strictly higher generation (6 > 5) cleanly takes over
        proc.register_connection("conn_next", 6, ["ai_1"])
        proc.enqueue("conn_hi", {"type": "act", "id": "r_hi_old", "action": "combat.fire"})
        proc.enqueue("conn_next", {"type": "act", "id": "r_next", "action": "combat.fire"})
        res2 = proc.tick()
        acks2 = {a["id"]: a for a in res2.acks}
        self.assertEqual(acks2["r_hi_old"]["code"], "actor_unauthorized")
        self.assertTrue(acks2["r_next"]["ok"])


if __name__ == "__main__":
    unittest.main()
